"""Convert reviewed workflow copy from stdin into a Studio draft request. No network calls.

Set NEXUS_LINKEDIN_TARGETS on Studio and this consumer to a JSON object:
{"ArchiTech":{"organization":"Ghabs Org","urn":"urn:li:organization:<GHABS_ID>"},
 "BioMe":{"organization":"BioSensAI","urn":"urn:li:organization:<BIOSENSAI_ID>"}}
Replace placeholders with verified numeric IDs. Never infer IDs from names.
Run: python scripts/linkedin_campaign_draft.py ArchiTech < reviewed-copy.txt
Submit the JSON to authenticated POST /api/workbench/campaigns/save only as a draft.
"""

import argparse
import json
import sys

from nexus.connectors.linkedin_targets import target_for


def draft(workflow_id: str, copy: str) -> dict:
    target = target_for(workflow_id)
    if not copy.strip() or len(copy) > 3000:
        raise ValueError("Provide only the selected LinkedIn copy (1–3000 characters)")
    return {
        "name": workflow_id,
        "workflow_id": workflow_id,
        "linkedin_urn": target["urn"],
        "channels": {"linkedin": {"content": copy}},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow_id")
    args = parser.parse_args()
    print(json.dumps(draft(args.workflow_id, sys.stdin.read())))
