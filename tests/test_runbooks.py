import pytest

from crew.runbooks import FOLDER, KnowledgeBaseRunbooks, LocalRunbooks

# What someone might search for, and the runbook that should come first. scripts/check_runbooks.py asks the Knowledge Base the same.
SEARCHES = {
    "function stopped by the platform at its time limit": "lambda-errors-and-timeouts.md",
    "exception with a traceback after a new release": "lambda-errors-and-timeouts.md",
    "how to roll back to the last working version": "lambda-errors-and-timeouts.md",
    "requests refused with 429 before the function starts": "lambda-throttling.md",
    "reserved concurrency too low": "lambda-throttling.md",
    "table rejects writes because of its capacity limit": "dynamodb.md",
    "DynamoDB access error": "dynamodb.md",
    "provider answers with 503": "payment-provider.md",
    "customers may have been charged twice": "payment-provider.md",
    "how to describe the customer impact in a postmortem": "writing-postmortems.md",
    "blameless follow-up actions": "writing-postmortems.md",
}


@pytest.mark.parametrize(("query", "runbook"), SEARCHES.items())
def test_local_search_finds_the_right_runbook(query, runbook):
    assert LocalRunbooks().search(query, 3)[0]["runbook"] == runbook


def test_local_search_limits():
    assert len(LocalRunbooks().search("payment order function", 2)) == 2
    assert LocalRunbooks().search("zebra", 3) == []


def test_every_runbook_is_expected_somewhere():
    assert {path.name for path in FOLDER.glob("*.md")} == set(SEARCHES.values())


def test_knowledge_base_results_look_like_local_ones():
    class Client:
        def retrieve(self, **request):
            assert request["retrievalConfiguration"] == {"managedSearchConfiguration": {"numberOfResults": 3}}
            return {"retrievalResults": [{"content": {"text": "x" * 9_000}, "location": {"s3Location": {"uri": "s3://bucket/dynamodb.md"}}}]}

    [passage] = KnowledgeBaseRunbooks(Client(), "ID").search("writes fail", 3)
    assert passage["runbook"] == "dynamodb.md" and len(passage["text"]) == 3_000
