"""Totals over saved records.

SQL state adds up in the database, so a total does not load the records. File
state adds up record by record. Both give the same numbers.
"""

from __future__ import annotations

from collections import Counter


def owner_of(record):
    return record.get("owner_id") or record.get("requester_nexus_id")


def count(studio, collection, by=(), *, owner=None, inside=None, **where) -> Counter:
    """How many records there are for each combination of the ``by`` fields.

    ``owner`` keeps one account's records. ``inside`` is (collection, status): keep
    records whose ID also names a record with that status there.
    """
    if studio.sql_state:
        return Counter(studio.sql_state.count(collection, by, owner, inside, where))

    def linked(identity):
        path = studio._path(inside[0], identity)
        return path.exists() and studio._read(path).get("status") == inside[1]

    return Counter(
        tuple(record.get(name) for name in by)
        for record in studio.records(collection, limit=None, **where)
        if (owner is None or owner_of(record) == owner) and (not inside or linked(record["id"]))
    )


def usage(studio, table, by=(), *, since="", owner=None) -> list[dict]:
    """Model calls since a UTC time, added up by provider, model and the ``by`` fields.

    ``by`` may include ``day``. Each group holds ``calls``, token sums, ``seconds``
    and how many calls were ``timed``. Its calls share one price: ``usd`` and
    ``source`` are as in ``estimate_cost``. ``reported`` says whether the provider
    reported tokens, ``metered`` whether it reported both prompt and completion.
    One combination can have several groups.
    """
    from nexus.core.studio_routing import token_rates

    tiers = sorted(
        {
            int((price.get("long_context") or {}).get("above_input_tokens") or 0)
            for price in ((table or {}).get("models") or {}).values()
        }
        - {0}
    )
    names = tuple(dict.fromkeys(("provider", "model", *by)))
    if studio.sql_state:
        groups = studio.sql_state.usage(names, tiers, since, owner)
    else:
        groups = _usage_from_files(studio, names, tiers, since, owner)
    for group in groups:
        rates, group["source"] = token_rates(
            table, group["provider"], group["model"], group.pop("smallest_prompt")
        )
        group["usd"] = (
            None
            if rates is None
            else (group["prompt_tokens"] * rates[0] + group["completion_tokens"] * rates[1]) / 1e6
        )
    return groups


def _usage_from_files(studio, names, tiers, since, owner):
    groups = {}
    for call in studio.records("invocation-traces", limit=None):
        created = str(call.get("created_at") or "")
        if created < since or owner is not None and owner_of(call) != owner:
            continue
        tokens = call.get("usage") or {}
        prompt, completion = tokens.get("prompt_tokens"), tokens.get("completion_tokens")
        total = tokens.get("total_tokens")
        reported = any(value is not None for value in (prompt, completion, total))
        metered = prompt is not None and completion is not None
        prompt, completion = prompt or 0, completion or 0
        values = {name: created[:10] if name == "day" else call.get(name) for name in names}
        tier = sum(prompt > limit for limit in tiers)
        group = groups.setdefault(
            (*values.values(), tier, reported, metered),
            {
                **values,
                "reported": reported,
                "metered": metered,
                "smallest_prompt": prompt,
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "seconds": 0.0,
                "timed": 0,
            },
        )
        seconds = call.get("duration_seconds") or 0
        group["smallest_prompt"] = min(group["smallest_prompt"], prompt)
        group["calls"] += 1
        group["prompt_tokens"] += prompt
        group["completion_tokens"] += completion
        group["total_tokens"] += prompt + completion if total is None else total
        group["seconds"] += max(seconds, 0)
        group["timed"] += seconds > 0
    return list(groups.values())
