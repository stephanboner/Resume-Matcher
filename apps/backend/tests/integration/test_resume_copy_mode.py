"""Copy mode persists the source CV without running the tailoring pipeline."""

import copy
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.database import Database
from app.main import app
from app.routers import resumes
from app.services.queue_worker import queue_manager


@pytest.mark.parametrize("entrypoint", ["standalone", "linked", "pipeline", "queue"])
async def test_copy_preserves_cv_and_leaves_the_master_editable_independently(
    entrypoint: str,
    isolated_db: Database,
    sample_resume: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extract = AsyncMock(
        side_effect=AssertionError("Copy must bypass keyword extraction")
    )
    generate = AsyncMock(side_effect=AssertionError("Copy must bypass text generation"))
    monkeypatch.setattr(resumes, "extract_job_keywords", extract)
    monkeypatch.setattr(resumes, "_generate_auxiliary_messages", generate)
    source = await isolated_db.create_resume_atomic_master(
        content="# Master resume",
        processed_data=sample_resume,
        processing_status="ready",
        title="Master CV",
        template_settings={"template": "modern"},
    )
    source_id = source["resume_id"]
    await isolated_db.put_resume_photo(
        source_id,
        settings={"cropX": 0, "cropY": 0, "cropWidth": 100, "cropHeight": 100, "size": 88},
        aspect_ratio=1.0,
        display_data=b"display",
        source_data=b"source",
        source_width=64,
        source_height=64,
    )
    original = await isolated_db.get_resume(source_id)
    assert original is not None
    job_id = None
    expected_title = "Master CV (Copy)"
    if entrypoint in {"linked", "pipeline"}:
        description = (
            "Firma: Zürcher Beispiel AG\nJobtitel: Python-Entwickler"
            if entrypoint == "linked"
            else "Python-Entwickler bei Zürcher Beispiel AG"
        )
        job = await isolated_db.create_job(description, resume_id=source_id)
        job_id = job["job_id"]
        expected_title = "Python-Entwickler @ Zürcher Beispiel AG"

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        if entrypoint == "queue":
            item = await isolated_db.create_queue_item(
                "queue-copy",
                source_id,
                "Python engineer at Synthetic Co",
                role="Software-Entwicklerin",
                company="Beispiel GmbH",
                prompt_id="copy",
            )
            saved = await queue_manager._tailor(item)
            copy_id = saved["resume_id"]
            item = await isolated_db.get_queue_item(item["item_id"])
            assert item is not None
            job_id = item["job_id"]
            expected_title = "Software-Entwicklerin @ Beispiel GmbH"
            assert (await queue_manager._tailor(item))["resume_id"] == copy_id
        elif entrypoint == "pipeline":
            response = await client.post(
                "/api/v1/resumes/improve",
                json={"resume_id": source_id, "job_id": job_id, "prompt_id": "copy"},
            )
            assert response.status_code == 200, response.text
            copy_id = response.json()["data"]["resume_id"]
        else:
            response = await client.post(
                f"/api/v1/resumes/{source_id}/copy",
                params={"job_id": job_id} if entrypoint == "linked" else None,
            )
            assert response.status_code == 201, response.text
            assert response.json()["title"] == expected_title
            copy_id = response.json()["resume_id"]

        saved = await isolated_db.get_resume(copy_id)
        assert saved is not None
        assert saved["title"] == expected_title
        assert saved["parent_id"] == source_id
        assert saved["is_master"] is False
        assert saved["processed_data"] == original["processed_data"]
        assert saved["template_settings"] == original["template_settings"]
        photo = await isolated_db.get_resume_photo(copy_id)
        assert photo is not None and photo["display_data"] == b"display"

        link = await isolated_db.get_improvement_by_tailored_resume(copy_id)
        if entrypoint == "standalone":
            assert link is None
        else:
            assert link is not None and link["job_id"] == job_id

        edited = copy.deepcopy(original["processed_data"])
        assert edited["workExperience"][0]["description"]
        edited["workExperience"][0]["description"].pop()
        patch = await client.patch(f"/api/v1/resumes/{copy_id}", json=edited)
        assert patch.status_code == 200, patch.text
        assert patch.json()["data"]["processed_resume"]["workExperience"][0][
            "description"
        ] == edited["workExperience"][0]["description"]
        assert await isolated_db.get_resume(source_id) == original

    extract.assert_not_awaited()
    generate.assert_not_awaited()
