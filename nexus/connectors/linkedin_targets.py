"""Server-owned workflow → LinkedIn organization routes. No posting or discovery by name."""

from __future__ import annotations

import json
import os
import re
import time

import requests

from nexus.connectors.linkedin import LinkedInClient, LinkedInConnectorError


def routes() -> dict[str, dict[str, str]]:
    """Return public routing metadata only. Never accept caller-supplied authors or credentials."""
    data = json.loads(os.getenv("NEXUS_LINKEDIN_TARGETS", "{}"))
    if not isinstance(data, dict) or len(data) > 100:
        raise ValueError("Invalid LinkedIn route configuration")
    result = {}
    for key, entry in data.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key)
            or not isinstance(entry, dict)
            or set(entry) - {"organization", "urn", "source_workflow_id"}
            or not {"organization", "urn"} <= set(entry)
            or not isinstance(entry.get("source_workflow_id", key), str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", entry.get("source_workflow_id", key))
            or not isinstance(entry["organization"], str)
            or not 1 <= len(entry["organization"].strip()) <= 120
            or not isinstance(entry["urn"], str)
            or not re.fullmatch(r"urn:li:organization:[1-9][0-9]{0,19}", entry["urn"])
        ):
            raise ValueError("Invalid LinkedIn organization route")
        result[key] = {
            "workflow_id": key,
            "source_workflow_id": entry.get("source_workflow_id", key),
            "organization": entry["organization"].strip(),
            "urn": entry["urn"],
        }
    return result


def target_for(workflow_id: str) -> dict[str, str]:
    if not isinstance(workflow_id, str) or not (route := routes().get(workflow_id)):
        raise ValueError("Choose a configured LinkedIn workflow and organization")
    return route


def _response(response):
    if response.status_code != 200:
        raise LinkedInConnectorError("LinkedIn authorization check failed")
    data = response.json()
    if not isinstance(data, dict):
        raise LinkedInConnectorError("Invalid LinkedIn response")
    return data


def verify_organization(token: str, target: dict[str, str]) -> None:
    """Verify app, grant, member role, and exact page identity; reject redirects and stale bindings."""
    if target_for(target["workflow_id"]) != target:
        raise LinkedInConnectorError("LinkedIn route changed; revise and validate the draft")
    client_id = os.getenv("NEXUS_LINKEDIN_CLIENT_ID")
    secret = os.getenv("NEXUS_LINKEDIN_CLIENT_SECRET")
    if not token or not client_id or not secret:
        raise LinkedInConnectorError("LinkedIn OAuth credentials are missing")
    try:
        grant = _response(
            requests.post(
                "https://www.linkedin.com/oauth/v2/introspectToken",
                data={"client_id": client_id, "client_secret": secret, "token": token},
                timeout=8,
                allow_redirects=False,
            )
        )
        scopes = set(re.split(r"[,\s]+", grant.get("scope") or ""))
        if (
            grant.get("active") is not True
            or grant.get("client_id") != client_id
            or grant.get("status", "active") != "active"
            or grant.get("auth_type") != "3L"
            or int(grant.get("expires_at", 0)) <= time.time()
            or "w_organization_social" not in scopes
            or not scopes.intersection({"r_organization_admin", "rw_organization_admin"})
        ):
            raise LinkedInConnectorError("LinkedIn organization OAuth grant is invalid")
        headers = LinkedInClient(token).build_headers()
        headers["Linkedin-Version"] = os.getenv("NEXUS_LINKEDIN_API_VERSION", "202611")

        def get(resource, params=None):
            return _response(
                requests.get(
                    "https://api.linkedin.com/rest/" + resource,
                    headers=headers,
                    params=params,
                    timeout=8,
                    allow_redirects=False,
                )
            )

        for start in range(0, 500, 50):
            page = get(
                "organizationAcls",
                {"q": "roleAssignee", "state": "APPROVED", "start": start, "count": 50},
            )
            if any(
                row.get("organization") == target["urn"]
                and row.get("state") == "APPROVED"
                and row.get("role") in {"ADMINISTRATOR", "CONTENT_ADMINISTRATOR"}
                for row in page["elements"]
            ):
                break
            if not any(
                link.get("rel") == "next" for link in page.get("paging", {}).get("links", [])
            ):
                raise LinkedInConnectorError("No approved LinkedIn page role")
        else:
            raise LinkedInConnectorError("LinkedIn page role not verified")
        org_id = target["urn"].split(":")[-1]
        org = get("organizations/" + org_id)
        if str(org.get("id")) != org_id or org.get("localizedName") != target["organization"]:
            raise LinkedInConnectorError("LinkedIn organization identity mismatch")
    except (
        requests.RequestException,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
    ):
        raise LinkedInConnectorError("LinkedIn authorization could not be verified") from None
