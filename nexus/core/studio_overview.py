"""Read-only operational summaries built from existing scoped records and services."""

from nexus.core.studio_configuration import digest
from nexus.core.studio_totals import count


def resource_versions(document):
    """Compare resource identity and content without returning configuration values."""
    result = {}
    for item in document.get("definitions", []):
        kind = item["collection"]
        result[f"{kind}:{item['id']}"] = digest(item["document"])
    for item in document.get("resources", []):
        kind = item["kind"]
        result[f"{kind}:{item['id']}"] = digest(
            {k: item.get(k) for k in ("kind", "id", "name", "description", "data")}
        )
    return result


class StudioOverview:
    recent_limit = 20

    def __init__(self, studio):
        self.studio = studio

    def visible(self, collection, actor, limit=None, **where):
        team = self.studio.team
        records = self.studio.records(
            collection, limit, keep=(lambda r: team.visible(r, actor)) if team else None, **where
        )
        return sorted(
            records,
            key=lambda r: (r.get("updated_at") or r.get("created_at") or "", r["id"]),
            reverse=True,
        )

    def comparison(self, releases):
        if len(releases) < 2:
            return None
        after, before = releases[:2]
        old, new = resource_versions(before["document"]), resource_versions(after["document"])
        return {
            "from_release_id": before["id"],
            "to_release_id": after["id"],
            "added": sorted(new.keys() - old.keys()),
            "removed": sorted(old.keys() - new.keys()),
            "changed": sorted(key for key in old.keys() & new.keys() if old[key] != new[key]),
        }

    def summary(self, actor=None):
        studio = self.studio
        owner = actor["nexus_id"] if studio.team and actor["role"] != "owner" else None
        ratings = studio.collaboration.count_feedback(actor)
        reports = self.visible("evaluation-reports", actor, self.recent_limit)
        builds = self.visible("builds", actor, self.recent_limit)
        releases = self.visible(
            "configuration-releases",
            actor,
            **{"metadata.build_id": tuple(build["id"] for build in builds)},
        )
        runs = {
            run["id"]: run
            for run in self.visible("runs", actor, id=tuple(report["id"] for report in reports))
        }
        evaluations = []
        for report in reports:
            evaluations.append(
                {
                    key: report.get(key)
                    for key in (
                        "id",
                        "name",
                        "suite_id",
                        "suite_revision",
                        "created_at",
                        "passed",
                        "total",
                        "complete",
                        "acceptance",
                        "experiment_id",
                    )
                }
                | {"status": runs.get(report["id"], {}).get("status", "unknown")}
            )
        items = []
        for build in builds:
            item = {
                "id": build["id"],
                "name": build.get("proposal", {}).get("name", build["id"]),
                "revision": build.get("revision"),
                "status": build.get("status"),
                "current_release_id": build.get("release_id"),
                "health": None,
                "health_status": "not_checked",
            }
            if build.get("status") == "saved":
                try:
                    lifecycle = studio.resource_lifecycle.inspect_build(build["id"], actor)
                    item["health"] = lifecycle.get("health_summary")
                    item["health_status"] = "available"
                except (ValueError, FileNotFoundError, KeyError):
                    item["health_status"] = "unavailable"
            history = [r for r in releases if r.get("metadata", {}).get("build_id") == build["id"]]
            try:
                item["comparison"] = self.comparison(history)
                item["comparison_status"] = (
                    "available" if item["comparison"] else "insufficient_history"
                )
            except (ValueError, KeyError, TypeError):
                item["comparison"] = None
                item["comparison_status"] = "unavailable"
            items.append(item)
        return {
            "format": "nexus-studio-overview/v1",
            "recent_limit": self.recent_limit,
            "scope": "workspace" if studio.team and actor["role"] == "owner" else "account",
            "feedback": {
                "total": ratings.total(),
                "helpful": ratings["1"],
                "needs_improvement": ratings["-1"],
            },
            "evaluations": {
                "total": count(studio, "evaluation-reports", owner=owner).total(),
                "completed": count(
                    studio, "evaluation-reports", owner=owner, inside=("runs", "completed")
                ).total(),
                "items": evaluations,
            },
            "builds": {"total": count(studio, "builds", owner=owner).total(), "items": items},
        }
