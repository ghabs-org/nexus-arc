"""Request a draft, never apply it. Requires STUDIO_URL and STUDIO_API_TOKEN."""

import argparse
import asyncio
import json
import os

from nexus.tools.studio_quick_build import create_quick_build


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request_id", help="Keep this ID and the same token for recovery")
    parser.add_argument("task", help="What should the proposed workflow do?")
    parser.add_argument("--api-only", action="store_true", help="Use HTTP instead of MCP discovery")
    args = parser.parse_args()
    result = asyncio.run(
        create_quick_build(
            os.environ["STUDIO_URL"],
            os.environ["STUDIO_API_TOKEN"],
            {"request_id": args.request_id, "task": args.task},
            api_only=args.api_only,
        )
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
