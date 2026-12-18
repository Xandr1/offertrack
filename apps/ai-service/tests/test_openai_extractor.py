from app.openai_extractor import OpenAiDraftExtractor
from app.settings import Settings


def test_passes_configured_timeout_to_openai_client(monkeypatch) -> None:
    created_client: dict[str, object] = {}

    class FakeOpenAI:
        def __init__(self, api_key: str, timeout: float) -> None:
            created_client["api_key"] = api_key
            created_client["timeout"] = timeout

    monkeypatch.setattr("app.openai_extractor.OpenAI", FakeOpenAI)

    extractor = OpenAiDraftExtractor(
        Settings(
            openai_api_key="test-key",
            openai_model="test-model",
            openai_timeout_seconds=12.5,
        )
    )

    assert isinstance(extractor.client, FakeOpenAI)
    assert created_client == {"api_key": "test-key", "timeout": 12.5}


def test_requests_no_storage_and_only_extracted_text() -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.openai_extractor import SYSTEM_PROMPT, ExtractedDraft

    vacancy = "Synthetic vacancy text only"
    responses = Mock()
    responses.parse.return_value = SimpleNamespace(output_parsed=Mock(spec=ExtractedDraft))
    client = Mock(responses=responses)
    extractor = OpenAiDraftExtractor(
        Settings(openai_model="test-model", openai_api_key="test-key"), client
    )
    extractor.extract(vacancy)
    responses.parse.assert_called_once_with(
        model="test-model",
        store=False,
        input=[
            {"role": "system", "content": SYSTEM_PROMPT.strip()},
            {"role": "user", "content": vacancy},
        ],
        text_format=ExtractedDraft,
    )
