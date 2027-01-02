"""
Run test prompts against the expected latest agent version.

The script:
1. Loads test prompts.
2. Checks that the latest agent version matches AGENT_VERSION.
3. Runs each prompt in a fresh conversation.
4. Captures responses and token usage.
5. Saves results to experiments/{experiment-name}/agent-responses.json.
"""

import json
import os
import sys
from datetime import datetime
from pathlib import Path

from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv


load_dotenv()


def load_test_prompts(test_prompts_dir):
    """Load test prompts from UTF-8 text files."""
    prompts = {}

    for prompt_file in sorted(Path(test_prompts_dir).glob("*.txt")):
        test_name = prompt_file.stem

        with open(prompt_file, "r", encoding="utf-8") as file:
            prompts[test_name] = file.read().strip()

    return prompts


def run_batch_tests(experiment_name):
    """Run tests and capture responses for one experiment."""
    test_prompts_dir = Path(__file__).parent / "test-prompts"
    test_prompts = load_test_prompts(test_prompts_dir)

    if not test_prompts:
        raise RuntimeError(
            f"No test prompts found in {test_prompts_dir}"
        )

    print(
        f"Running {len(test_prompts)} test prompts "
        f"for experiment: {experiment_name}"
    )
    print("=" * 80)

    client = AIProjectClient(
        endpoint=os.environ["AZURE_AI_PROJECT_ENDPOINT"],
        credential=DefaultAzureCredential(),
    )

    openai_client = client.get_openai_client()

    # Check the expected latest agent version.
    agent_name = os.environ.get("AGENT_NAME", "trail-guide")
    expected_version = os.environ.get("AGENT_VERSION")

    if not expected_version:
        raise RuntimeError(
            "AGENT_VERSION is not set. "
            "For the baseline, set it to 3."
        )

    agent_info = client.agents.get(agent_name=agent_name)
    latest_version = str(agent_info.versions.latest.version)

    if latest_version != expected_version:
        raise RuntimeError(
            f"Expected agent version {expected_version}, "
            f"but latest version is {latest_version}."
        )

    agent = client.agents.get_version(
        agent_name=agent_name,
        agent_version=expected_version,
    )

    print(
        f"Using agent: {agent.name} "
        f"(id: {agent.id}, version: {agent.version})"
    )
    print(f"Model: {agent.definition.model}")

    results = {
        "experiment": experiment_name,
        "timestamp": datetime.now().isoformat(),
        "agent_id": agent.id,
        "agent_name": agent.name,
        "agent_version": agent.version,
        "model": agent.definition.model,
        "test_results": [],
    }

    for test_name, prompt_text in test_prompts.items():
        print(f"\nTesting: {test_name}")
        print(f"   Prompt: {prompt_text[:60]}...")

        # Each test starts with an empty conversation.
        conversation = openai_client.conversations.create()

        openai_client.conversations.items.create(
            conversation_id=conversation.id,
            items=[
                {
                    "type": "message",
                    "role": "user",
                    "content": prompt_text,
                }
            ],
        )

        response = openai_client.responses.create(
            conversation=conversation.id,
            extra_body={
                "agent_reference": {
                    "name": agent_name,
                    "type": "agent_reference",
                }
            },
            input="",
        )

        response_text = response.output_text

        usage = getattr(response, "usage", None)

        token_usage = {
            "prompt_tokens": (
                getattr(usage, "input_tokens", None)
                if usage else None
            ),
            "completion_tokens": (
                getattr(usage, "output_tokens", None)
                if usage else None
            ),
            "total_tokens": (
                getattr(usage, "total_tokens", None)
                if usage else None
            ),
        }

        results["test_results"].append(
            {
                "test_name": test_name,
                "prompt": prompt_text,
                "response": response_text,
                "token_usage": token_usage,
                "run_id": getattr(response, "id", None),
            }
        )

        print(
            "   Response captured "
            f"({token_usage['total_tokens']} tokens)"
        )

    # Save results in the repository's experiments directory.
    repo_root = Path(__file__).resolve().parents[2]
    experiment_dir = repo_root / "experiments" / experiment_name
    experiment_dir.mkdir(parents=True, exist_ok=True)

    results_file = experiment_dir / "agent-responses.json"

    with open(results_file, "w", encoding="utf-8") as file:
        json.dump(
            results,
            file,
            indent=2,
            ensure_ascii=False,
        )

    total_tokens = sum(
        result["token_usage"]["total_tokens"] or 0
        for result in results["test_results"]
    )

    print("\n" + "=" * 80)
    print(f"Results saved to: {results_file}")
    print(f"Total tests: {len(results['test_results'])}")
    print(f"Total tokens used: {total_tokens}")

    return results_file


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(
            "Usage: python src/tests/run_batch_tests.py "
            "<experiment-name>"
        )
        sys.exit(1)

    run_batch_tests(sys.argv[1])