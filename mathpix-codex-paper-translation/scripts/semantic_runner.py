"""Resume immutable response evidence and schedule actual in-flight Responses API jobs."""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from statistics import median
from semantic_batches import Context, kind, pack, size
from translation_routing import first_pass_role


def run_semantic(
    api, plan_path, glossary_path, out, config, factory, retry_uncertain, sleep
):
    plan_path, glossary_path, out = map(Path, (plan_path, glossary_path, out))
    plan = api.read_json(plan_path)
    units = api.validate_units(plan)
    routing = config.get("routing")
    if routing and any("tokens" not in u and u.get("protected", u["source"]) != u["source"] for u in units):
        raise api.WorkflowError("Routed translation requires the original tokens for reversible backfill")
    glossary = api.read_json(glossary_path)
    if not isinstance(glossary, (dict, list)):
        raise api.WorkflowError("Glossary must be an array or object")
    ctx = Context(plan, glossary)
    binding = api.make_binding(
        plan_path.read_bytes(), glossary_path.read_bytes(), config
    )
    fp = api.digest(api.encoded(binding))
    manifest = out / "manifest.json"
    if manifest.exists():
        m = api.read_json(manifest)
        if m.get("fingerprint") != fp or m.get("binding") != binding:
            raise api.WorkflowError(
                "Output belongs to a different plan, glossary or configuration"
            )
    else:
        if any(x.name != ".translation.lock" for x in out.iterdir()):
            raise api.WorkflowError("Unbound output directory")
        (out / "responses").mkdir(exist_ok=True)
        api.write_json(
            manifest,
            {"binding": binding, "fingerprint": fp, "created_at_utc": api.now()},
        )
    bank = out / "units"
    bank.mkdir(exist_ok=True)
    byid = {u["id"]: u for u in units}
    roles = {u["id"]: first_pass_role(u) for u in units} if routing else {}

    def batches(pending, scales=None):
        packed = pack(pending, scales, config.get("batch_size"))
        if not routing:
            return packed
        homogeneous = []
        for batch in packed:
            groups = defaultdict(list)
            for unit in batch:
                groups[roles[unit["id"]]].append(unit)
            homogeneous.extend(groups.values())
        return homogeneous

    def request_config(batch, role):
        if not routing:
            return config
        if role == "repair":
            if len(batch) != 1:
                raise api.WorkflowError("A validation repair must contain exactly one source unit")
        elif role not in ("plain", "math") or any(roles[u["id"]] != role for u in batch):
            raise api.WorkflowError("Request route differs from its source units")
        return {**config, **routing[role], "request_role": role}

    def client(settings):
        return factory(settings) if routing else factory()

    paths = {
        u["id"]: bank / f"{i:06d}-{api.digest(u['id'])[:12]}.json"
        for i, u in enumerate(units)
    }
    accepted = {}
    attempts = Counter()
    validation_failed = set()
    repair_attempted = set()
    errors = {}
    unknown = set()
    held = set()
    waiting = []
    records = {}
    usage = {}
    scales = {}
    observed = defaultdict(list)
    fatal = []
    ambiguous_batches = []
    new_jobs = 0
    completed = 0
    exposure = 0
    stable = 0
    limited = 0
    cap = config.get("workers") or 3
    baseline_rate = None
    trial = []
    recent = []
    allow_trial = True
    initial = batches(units)
    plan_out = {
        "strategy": config["policy"],
        "token_count": "offline estimate of protected targets",
        "batches": [
            {
                "ids": [u["id"] for u in batch],
                "family": kind(batch[-1]),
                "target_tokens_estimate": sum(map(size, batch)),
                "context": ctx.select(batch),
                **({"request_role": roles[batch[0]["id"]], **routing[roles[batch[0]["id"]]]} if routing else {}),
            }
            for batch in initial
        ],
    }
    frozen = out / "request-plan.json"
    if frozen.exists():
        plan_out = api.read_json(frozen)
    else:
        plan_out["fingerprint"] = fp
        api.write_json(frozen, plan_out)
    if plan_out.get("fingerprint", fp) != fp:
        raise api.WorkflowError("Frozen plan belongs to another input")
    frozen_contexts = {tuple(b["ids"]): b["context"] for b in plan_out["batches"]}
    event_paths = {}

    class SavedContext:
        def __init__(self, value):
            self.value = value

        def select(self, batch):
            return self.value

    def context_for(event):
        saved = event.get("request_context") or frozen_contexts.get(
            tuple(event["unit_ids"])
        )
        return SavedContext(saved) if saved is not None else ctx

    def known_event(event):
        ids = event.get("unit_ids", [])
        if (
            not ids
            or len(set(ids)) != len(ids)
            or ids != [u["id"] for u in units if u["id"] in ids]
        ):
            raise api.WorkflowError("Invalid saved semantic request IDs")
        batch = [byid[k] for k in ids]
        settings = request_config(batch, event.get("request_role"))
        if routing and (event.get("requested_model"), event.get("thinking_level")) != (settings["model"], settings["thinking"]):
            raise api.WorkflowError("Saved model or reasoning effort differs from its route")
        prompt = api.batch_prompt(batch, context_for(event))
        expected = api.digest(
            api.request_body(
                prompt,
                api.SYSTEM,
                config["max_output_tokens"],
                settings["thinking"],
                api.SCHEMA,
                model=settings["model"],
                background=config.get("background", True),
            )
        )
        if (
            event.get("fingerprint") != fp
            or event.get("config_sha256") != api.digest(api.encoded(settings))
            or event.get("unit_hashes")
            != {u["id"]: api.digest(api.encoded(u)) for u in batch}
            or event.get("prompt_sha256") != api.digest(prompt)
            or event.get("request_sha256") != expected
        ):
            raise api.WorkflowError(
                "Saved semantic request binding differs from the source"
            )
        return ids, settings

    def ingest(path, event=None):
        if event is None:
            event = api.read_json(path)
        ids, settings = known_event(event)
        response = event["response"]
        if (
            event.get("response_id")
            and response.get("response_id") != event["response_id"]
        ):
            raise api.WorkflowError("Recovered response ID differs from the saved ID")
        if response.get("request_sha256") != event["request_sha256"]:
            raise api.WorkflowError("Response digest differs")
        attempts.update(ids)
        if settings.get("request_role") == "repair":
            repair_attempted.update(ids)
        u = response.get("usage_metadata") or {}
        usage[path.name] = u
        family = kind(byid[ids[-1]])
        weight = sum(size(byid[k]) for k in ids)
        if u.get("output_tokens") and weight:
            observed[family].append(u["output_tokens"] / weight)
            typical = median(observed[family][-6:])
            from semantic_batches import LIMITS

            scales[family] = min(
                1.0,
                max(
                    0.35,
                    0.8 * config["max_output_tokens"] / (typical * LIMITS[family][1]),
                ),
            )
        if response.get("status") in {"failed", "cancelled"}:
            # The service has confirmed the job is terminal; other responses can still be recovered.
            code = response.get("error_code")
            if code in {
                "insufficient_quota",
                "billing_hard_limit_reached",
                "invalid_api_key",
                "model_not_found",
            }:
                fatal.append("Remote terminal error: " + code)
            for k in ids:
                errors[k] = "Remote terminal status: " + response["status"]
            return
        if (
            response.get("status") == "incomplete"
            and (response.get("incomplete_details") or {}).get("reason")
            == "max_output_tokens"
        ):
            for k in ids:
                errors[k] = "output budget reached"
            return
        api.validate_response(response, settings, allow_empty=bool(routing))
        issues = {}
        try:
            valid = api.receipts_from_event(
                path, event, units, context_for(event), settings, fp, out, issues
            )
        except api.WorkflowError as e:
            if "Translation JSON" not in str(e):
                raise
            valid = {}
            issues = dict.fromkeys(ids, "Malformed structured translation")
        errors.update(issues)
        if routing and settings["request_role"] != "repair":
            validation_failed.update(issues)
        for k, receipt in valid.items():
            if k in accepted and accepted[k] != receipt:
                raise api.WorkflowError("Duplicate accepted evidence for one ID")
            if paths[k].is_file() and api.read_json(paths[k]) != receipt:
                raise api.WorkflowError("Modified cached receipt")
            if not paths[k].is_file():
                api.write_json(paths[k], receipt)
            accepted[k] = receipt
            errors.pop(k, None)

    saved_repairs = set()
    saved_events = [(path, api.read_json(path)) for path in sorted((out / "responses").glob("*.json"))]
    if routing:
        saved_events.sort(key=lambda item: (item[1].get("timestamp_utc", ""), item[1].get("request_role") == "repair"))
    for path, event in saved_events:
        ids, settings = known_event(event)
        if settings.get("request_role") == "repair":
            saved_repairs.update(ids)
        st = event["status"]
        if st == "received":
            ingest(path, event)
        elif st == "background_pending" and event.get("response_id"):
            waiting.append((path, ids))
            held.update(ids)
        elif (
            st in ("in_flight", "network_unknown", "local_error")
            and not retry_uncertain
        ):
            ambiguous_batches.append(set(ids))
        elif st == "http_error" and (
            event.get("http_status") in (401, 403)
            or event.get("error_code")
            in ("insufficient_quota", "billing_hard_limit_reached")
        ):
            # A new invocation may follow an account fix; this event was explicitly rejected.
            pass
    if saved_repairs - validation_failed:
        raise api.WorkflowError("Saved repair has no corresponding first-pass validation failure")
    del saved_events
    for ambiguous in ambiguous_batches:
        outstanding = ambiguous - set(accepted) - held
        if outstanding:
            unknown.update(outstanding)
            exposure += 1
    for k, path in paths.items():
        if path.exists() and k not in accepted:
            raise api.WorkflowError("Orphaned cached receipt")

    # A later read-only replay should preserve the original completion time and latency metrics.
    final_path = out / "translations.json"
    if final_path.is_file():
        saved = api.read_json(final_path)
        if (
            len(accepted) != len(units)
            or saved.get("fingerprint") != fp
            or saved.get("status") != "translation_structure_complete"
            or saved.get("translations") != [accepted[u["id"]] for u in units]
            or saved.get("all_restored") is not True
        ):
            raise api.WorkflowError(
                "Completed translation differs from the verified responses"
            )
        return saved

    def status(state):
        totalin = sum(x.get("input_tokens", 0) for x in usage.values())
        totalout = sum(x.get("output_tokens", 0) for x in usage.values())
        words = sum(len(re.findall(r"[A-Za-z]+", byid[k]["source"])) for k in accepted)
        metrics = {
            "input_tokens": totalin,
            "output_tokens": totalout,
            "tokens_per_1000_accepted_source_words": round(
                (totalin + totalout) * 1000 / words, 2
            )
            if words
            else None,
        }
        since = api.read_json(manifest)["created_at_utc"]
        metrics["elapsed_seconds_from_start"] = round(
            (
                datetime.fromisoformat(api.now()) - datetime.fromisoformat(since)
            ).total_seconds(),
            2,
        )
        metrics["reasoning_tokens"] = sum(
            (x.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
            for x in usage.values()
        )
        data = {
            "status": state,
            "fingerprint": fp,
            "total_units": len(units),
            "accepted_units": len(accepted),
            "unknown_ids": sorted(unknown - set(accepted)),
            "unresolved_ids": sorted(set(byid) - set(accepted)),
            "validation_issues": {k: v for k, v in errors.items() if k not in accepted},
            "in_flight_limit": cap,
            "requests_started_this_process": new_jobs,
            "terminal_requests_this_process": completed,
            "usage": metrics,
            "outcome": fatal,
            "semantic_review": "not_performed",
        }
        api.write_json(out / "state.json", data)
        return data

    def poll(path):
        event = api.read_json(path)
        _, settings = known_event(event)
        rid = event["response_id"]
        for delay in (0, 2, 5, 10, 20):
            if delay:
                sleep(delay)
            try:
                response = client(settings).retrieve(rid, event["request_sha256"])
                if response.get("response_id") != rid:
                    raise api.WorkflowError("Wrong background response ID")
                event.update(status="received", response=response)
                api.write_json(path, event)
                return path
            except api.RequestError as err:
                if err.status in (401, 403, 404):
                    raise
        raise api.RequestError(0, "background_poll", unknown=True)

    def submit(batch, settings):
        ids = [u["id"] for u in batch]
        value = ctx.select(batch)
        return api.request_with_retries(
            client(settings),
            api.batch_prompt(batch, SavedContext(value)),
            settings,
            out,
            ids,
            api.SCHEMA,
            sleep,
            fingerprint=fp,
            unit_hashes={u["id"]: api.digest(api.encoded(u)) for u in batch},
            request_context=value,
            on_event=lambda path: event_paths.update({tuple(ids): path}),
        )[1]

    def new_batch():
        skip = set(accepted) | held | unknown | repair_attempted
        pending = [u for u in units if u["id"] not in skip
                   and (attempts[u["id"]] < 2 or u["id"] in validation_failed)]
        if not pending:
            return []
        repairs = [u for u in pending if attempts[u["id"]]]
        if repairs:
            return repairs[:1]
        options = batches(pending, scales)
        return max(
            options,
            key=lambda batch: (kind(batch[-1]) == "derivation", sum(map(size, batch))),
        )

    status("translating")
    active = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        while True:
            while len(active) < cap:
                if waiting:
                    path, ids = waiting.pop(0)
                    active[pool.submit(poll, path)] = (ids, time.monotonic(), path)
                    continue
                if fatal or len(active) + exposure >= cap:
                    break
                batch = new_batch()
                if not batch:
                    break
                ids = [u["id"] for u in batch]
                held.update(ids)
                new_jobs += 1
                role = "repair" if ids[0] in validation_failed else roles.get(ids[0])
                settings = request_config(batch, role)
                active[pool.submit(submit, batch, settings)] = (ids, time.monotonic(), None)
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                ids, start, old = active.pop(future)
                try:
                    path = future.result()
                except (api.WorkflowError, OSError) as exc:
                    path = old or event_paths.get(tuple(ids))
                    event = api.read_json(path) if path else {}
                    if event.get("status") == "background_pending" and not old:
                        waiting.insert(0, (path, ids))
                        continue
                    if event.get("status") == "received":
                        pass
                    elif event.get("status") in {
                        "in_flight",
                        "network_unknown",
                        "background_pending",
                        "local_error",
                    }:
                        exposure += 1
                        if event.get("response_id"):
                            fatal.append(
                                "background GET interrupted; resume original ID"
                            )
                        else:
                            unknown.update(ids)
                        continue
                    else:
                        fatal.append(
                            f"request stopped: {getattr(exc, 'status', type(exc).__name__)} {getattr(exc, 'code', '') or ''}"
                        )
                        continue
                held.difference_update(ids)
                ingest(path)
                completed += 1
                elapsed = max(0.001, time.monotonic() - start)
                weight = sum(size(byid[k]) for k in ids)
                hit = 429 in api.read_json(path).get("previous_http_statuses", [])
                if not config.get("workers"):
                    if hit:
                        cap = max(1, cap - 1)
                        stable = 0
                        allow_trial = False
                        limited += 1
                    elif all(k in accepted for k in ids):
                        rate = weight / elapsed
                        stable += 1
                        if cap == 4:
                            trial.append(rate * 4)
                            if (
                                len(trial) >= 4
                                and baseline_rate
                                and median(trial) < 0.85 * baseline_rate
                            ):
                                cap = 3
                                allow_trial = False
                        else:
                            recent.append(rate * cap)
                            if stable >= 3 and allow_trial:
                                baseline_rate = median(recent[-3:])
                                cap = min(4, cap + 1)
                                stable = 0
                records[path.name] = {
                    "ids": ids,
                    "target_tokens_estimate": weight,
                    "observed_seconds": round(elapsed, 2),
                    "limit_after": cap,
                    "rate_limited": hit,
                }
                print(f"accepted {len(accepted)}/{len(units)}; limit {cap}", flush=True)
                status("translating")
    old_metrics = (
        api.read_json(out / "request-metrics.json")
        if (out / "request-metrics.json").exists()
        else {}
    )
    api.write_json(out / "request-metrics.json", {**old_metrics, **records})
    if len(accepted) != len(units):
        status("needs_recovery")
        raise api.WorkflowError(
            f"Saved {len(accepted)}/{len(units)} units; see state.json for pending IDs and outcomes"
        )
    final = status("translation_structure_complete")
    final.update(
        translations=[accepted[u["id"]] for u in units],
        all_restored=all(v["restored"] for v in accepted.values()),
        finished_at_utc=api.now(),
    )
    api.write_json(out / "translations.json", final)
    return final
