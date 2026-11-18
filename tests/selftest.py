"""End-to-end self-test for the Dependency Alert API.

Runs entirely on the Python standard library so it works inside the slim
Docker container as well as on a host.  Point it at a running server:

    python tests/selftest.py            # default http://127.0.0.1:8000
    BASE_URL=http://host:8000 python tests/selftest.py

Exits non-zero on any failed check.  Covers graph validation/replacement,
report sequence semantics, suppression rules, recovery reclassification and
key concurrent interleavings.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} {detail}")
        print(f"  FAIL  {name} {detail}")


def request(method: str, path: str, body: dict | None = None,
            token: str | None = None, auth: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-Environment-Token"] = token
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def reset(token: str | None = None) -> None:
    status, _ = request("POST", "/admin/reset", token=token)
    assert status == 200, status


def create_env(name: str):
    # Environment names are globally unique; suffix keeps repeated self-test
    # runs against the same database working.
    return request("POST", "/environments", {"name": f"{name}-{os.getpid()}-{RUN_ID}"})


RUN_ID = os.urandom(4).hex()


# ---------------------------------------------------------------------------
# Test graphs
# ---------------------------------------------------------------------------

# A -> B -> D, A -> C -> D, plus X -> Y  (edges stored as "downstream deps on upstream")
GRAPH_V1 = {
    "version": "v1",
    "services": [
        {"name": "A", "dependencies": ["B", "C"]},
        {"name": "B", "dependencies": ["D"]},
        {"name": "C", "dependencies": ["D"]},
        {"name": "D", "dependencies": []},
        {"name": "X", "dependencies": ["Y"]},
        {"name": "Y", "dependencies": []},
    ],
}

# v2: same A/B/C/D topology (states preserved), Y removed, Z added (X->Z)
GRAPH_V2 = {
    "version": "v2",
    "services": [
        {"name": "A", "dependencies": ["B", "C"]},
        {"name": "B", "dependencies": ["D"]},
        {"name": "C", "dependencies": ["D"]},
        {"name": "D", "dependencies": []},
        {"name": "X", "dependencies": ["Z"]},
        {"name": "Z", "dependencies": []},
    ],
}

CYCLIC_GRAPH = {
    "services": [
        {"name": "A", "dependencies": ["B"]},
        {"name": "B", "dependencies": ["C"]},
        {"name": "C", "dependencies": ["A"]},
    ]
}

UNKNOWN_REF_GRAPH_BAD = {
    "services": [{"name": "A", "dependencies": ["GHOST"]}]
}


def test_graph_validation() -> None:
    print("[T1] graph validation & atomic replacement")
    reset()

    status, body = request("GET", "/alerts")
    check("alerts before any graph -> 409", status == 409, str(body))

    status, body = request("POST", "/graph", CYCLIC_GRAPH)
    check("cyclic graph rejected 422", status == 422 and body["error"] == "invalid_graph", str(body))

    status, body = request("POST", "/graph", UNKNOWN_REF_GRAPH_BAD)
    check("unknown reference rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", {
        "services": [
            {"name": "A", "dependencies": ["B"]},
            {"name": "A", "dependencies": []},
            {"name": "B", "dependencies": []},
        ]
    })
    check("duplicate service rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", {
        "services": [
            {"name": "A", "dependencies": ["B", "B"]},
            {"name": "B", "dependencies": []},
        ]
    })
    check("duplicate edge rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", {
        "services": [{"name": "A", "dependencies": ["A"]}]
    })
    check("self dependency rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", GRAPH_V1)
    check("valid graph accepted", status == 200 and body["revision"] == 1, str(body))
    check("edge count correct", body["edge_count"] == 5, str(body))

    # Rejected replacement must keep the old version.
    status, _ = request("POST", "/graph", CYCLIC_GRAPH)
    status, body = request("GET", "/graph")
    check(
        "old graph retained after rejected replacement",
        status == 200 and body["revision"] == 1 and body["version"] == "v1",
        str(body),
    )

    status, body = request("POST", "/graph", GRAPH_V1)
    check("re-commit increments revision", status == 200 and body["revision"] == 2, str(body))


def test_report_semantics() -> None:
    print("[T2] report sequence semantics")
    reset()
    request("POST", "/graph", GRAPH_V1)

    status, body = request("POST", "/reports", {"service": "NOPE", "seq": 1, "status": "fault"})
    check("unknown service report -> 404", status == 404, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 0, "status": "fault"})
    check("non-positive seq -> 422", status == 422, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 1, "status": "fault"})
    check("first fault applied", status == 200 and body["applied"] is True, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 1, "status": "fault"})
    check(
        "same seq same content idempotent retry",
        status == 200 and body["applied"] is False and body["duplicate"] is True,
        str(body),
    )

    status, body = request("POST", "/reports", {"service": "D", "seq": 1, "status": "recover"})
    check("same seq different content -> 409", status == 409, str(body))

    # State must not have been changed by the conflicting retry.
    status, alerts = request("GET", "/alerts")
    d_down = "D" in alerts["down_services"]
    check("conflict did not change state", d_down, str(alerts))

    status, body = request("POST", "/reports", {"service": "D", "seq": 3, "status": "recover"})
    check("higher seq applies (gaps allowed)", status == 200 and body["applied"] is True, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 2, "status": "fault"})
    check("late lower seq -> 409", status == 409, str(body))

    status, alerts = request("GET", "/alerts")
    check("late report never rolls state back", "D" not in alerts["down_services"], str(alerts))

    status, body = request("POST", "/reports", {"service": "D", "seq": 3, "status": "fault"})
    check("retry of old seq after newer state -> 409", status == 409, str(body))


def test_suppression() -> None:
    print("[T3] suppression: only all-faulty paths suppress; healthy/unreported cut paths")
    reset()
    request("POST", "/graph", GRAPH_V1)

    def fault(svc: str, seq: int):
        return request("POST", "/reports", {"service": svc, "seq": seq, "status": "fault"})

    fault("D", 1)
    fault("B", 1)
    fault("A", 1)

    status, alerts = request("GET", "/alerts")
    actionable = [f["service"] for f in alerts["actionable_faults"]]
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check("root D is actionable", actionable == ["D"], str(alerts))
    check("B suppressed by D", "B" in suppressed and suppressed["B"]["root_causes"] == ["D"], str(alerts))
    check(
        "A suppressed only via all-down B-D path (C healthy cuts the other branch)",
        "A" in suppressed and suppressed["A"]["root_causes"] == ["D"],
        str(alerts),
    )
    check(
        "A path list only contains all-down paths",
        suppressed["A"]["paths"] == [["A", "B", "D"]],
        str(suppressed["A"]),
    )

    # C becomes faulty too: second all-down path opens.
    fault("C", 1)
    _, alerts = request("GET", "/alerts")
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check(
        "A gains second all-down path A-C-D",
        suppressed["A"]["paths"] == [["A", "B", "D"], ["A", "C", "D"]],
        str(suppressed["A"]),
    )

    # B recovers: A must stay suppressed via C, B becomes actionable if still down?
    # B is up now -> A's B-branch is cut, C-branch still all down.
    request("POST", "/reports", {"service": "B", "seq": 2, "status": "recover"})
    _, alerts = request("GET", "/alerts")
    actionable = [f["service"] for f in alerts["actionable_faults"]]
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check("after B recovery: D remains actionable", actionable == ["D"], str(alerts))
    check(
        "A remains suppressed via C only; B removed from suppressed (healthy)",
        "A" in suppressed and "B" not in suppressed
        and suppressed["A"]["paths"] == [["A", "C", "D"]],
        str(alerts),
    )

    # D recovers: C is still faulty with no faulty upstream, so C becomes the
    # root (actionable) and A stays suppressed via the all-down A->C path --
    # reclassification happens immediately, no resend needed.
    request("POST", "/reports", {"service": "D", "seq": 2, "status": "recover"})
    _, alerts = request("GET", "/alerts")
    actionable = sorted(f["service"] for f in alerts["actionable_faults"])
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check(
        "D recovery immediately makes C the new actionable root",
        actionable == ["C"],
        str(alerts),
    )
    check(
        "A reclassified to suppressed-by-C without resend",
        "A" in suppressed and suppressed["A"]["root_causes"] == ["C"]
        and suppressed["A"]["paths"] == [["A", "C"]],
        str(alerts),
    )

    # C recovers too: A is still faulty but no all-down path remains at all,
    # so it must immediately become actionable.
    request("POST", "/reports", {"service": "C", "seq": 2, "status": "recover"})
    _, alerts = request("GET", "/alerts")
    actionable = sorted(f["service"] for f in alerts["actionable_faults"])
    check(
        "once all all-down paths are cut, A becomes actionable without resend",
        actionable == ["A"],
        str(alerts),
    )
    check("no suppressed faults remain", alerts["suppressed_faults"] == [], str(alerts))
    check("healthy list includes recovered B, C and D",
          {"B", "C", "D"}.issubset(set(alerts["healthy_services"])), str(alerts))

    # Never-reported nodes cut paths.  Fresh graph: X down, Y never reported.
    reset()
    request("POST", "/graph", GRAPH_V1)
    fault("X", 1)
    _, alerts = request("GET", "/alerts")
    actionable = [f["service"] for f in alerts["actionable_faults"]]
    check("unreported upstream Y means X stays actionable", actionable == ["X"], str(alerts))
    check("Y listed as unreported", "Y" in alerts["unreported_services"], str(alerts))

    # A single isolated fault with no upstream is always actionable.
    fault("Y", 1)
    _, alerts = request("GET", "/alerts")
    actionable = sorted(f["service"] for f in alerts["actionable_faults"])
    suppressed = {f["service"] for f in alerts["suppressed_faults"]}
    check("Y root actionable", "Y" in actionable, str(alerts))
    check("X now suppressed by Y", "X" in suppressed, str(alerts))


def test_graph_replace_preserves_state() -> None:
    print("[T4] graph replacement preserves same-named states; dropped node state hidden")
    reset()
    request("POST", "/graph", GRAPH_V1)
    request("POST", "/reports", {"service": "D", "seq": 1, "status": "fault"})
    request("POST", "/reports", {"service": "B", "seq": 7, "status": "fault"})
    request("POST", "/reports", {"service": "Y", "seq": 1, "status": "fault"})

    status, body = request("POST", "/graph", GRAPH_V2)
    check("v2 accepted", status == 200 and body["revision"] == 2, str(body))
    check(
        "same-named service states in the new graph are preserved",
        set(body["preserved_state"]) == {"B", "D"},
        str(body),
    )

    _, alerts = request("GET", "/alerts")
    check("D still down after swap", "D" in alerts["down_services"], str(alerts))
    check("B still down after swap", "B" in alerts["down_services"], str(alerts))
    check("dropped-node state not exposed", "Y" not in alerts["down_services"], str(alerts))
    check("new node Z reported as unreported", "Z" in alerts["unreported_services"], str(alerts))

    # Sequence numbers preserved as well: seq 7 already used for B.
    status, body = request("POST", "/reports", {"service": "B", "seq": 7, "status": "fault"})
    check("seq history preserved across swap (idempotent)", body["duplicate"] is True, str(body))
    status, _ = request("POST", "/reports", {"service": "B", "seq": 6, "status": "recover"})
    check("stale seq after swap still rejected", status == 409)

    # And if Y comes back in a later version, its old state resurfaces.
    status, _ = request("POST", "/graph", GRAPH_V1)
    _, alerts = request("GET", "/alerts")
    check("re-added Y shows its preserved down state", "Y" in alerts["down_services"], str(alerts))


def test_concurrency() -> None:
    print("[T5] concurrent interleavings")
    reset()
    request("POST", "/graph", GRAPH_V1)

    # 5a: parallel reports with distinct seqs for one service.  Under real
    # at processing time must be rejected (409) and state may never roll back.
    seqs = [2, 5, 3, 8, 1]
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = [
            pool.submit(request, "POST", "/reports",
                        {"service": "A", "seq": s, "status": "fault" if s % 2 else "recover"})
            for s in seqs
        ]
        results = [f.result() for f in futs]
    ok = [b for st, b in results if st == 200]
    stale_pairs = [(st, b) for st, b in results if st == 409 and "stale" in b["detail"]]
    stale_seqs = [s for s in seqs if any(f"seq {s} <" in b["detail"] for _, b in stale_pairs)]
    applied_seqs = sorted(b["seq"] for b in ok if b["applied"])
    check(
        "applied seqs form a strictly increasing chain",
        all(a < b for a, b in zip(applied_seqs, applied_seqs[1:])),
        str(results),
    )
    check(
        "a report rejected as stale is one that arrived out of order",
        all(s < max(applied_seqs) for s in stale_seqs),
        str(results),
    )
    check("no unexpected error codes", all(st in (200, 409) for st, _ in results), str(results))
    _, alerts = request("GET", "/alerts")
    # Final state matches the content of the highest-seq report (seq 8 -> recover),
    # proving a late low seq never rolled the state backwards.
    check(
        "state never rolled back: A reflects highest seq (seq 8 recover -> up)",
        "A" in alerts["healthy_services"],
        str(alerts),
    )

    # 5b: burst of identical (service, seq, content): one apply, rest idempotent.
    reset()
    request("POST", "/graph", GRAPH_V1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(request, "POST", "/reports",
                            {"service": "A", "seq": 1, "status": "fault"})
                for _ in range(8)]
        burst = [f.result() for f in futs]
    applied = sum(1 for st, b in burst if st == 200 and b["applied"])
    dupes = sum(1 for st, b in burst if st == 200 and b["duplicate"])
    check("identical concurrent retries: exactly 1 apply", applied == 1, str(burst))
    check("identical concurrent retries: 7 idempotent", dupes == 7, str(burst))

    # 5c: same seq, different content in parallel: one wins, others 409, no crash.
    reset()
    request("POST", "/graph", GRAPH_V1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(request, "POST", "/reports",
                        {"service": "A", "seq": 1, "status": "fault"}),
            pool.submit(request, "POST", "/reports",
                        {"service": "A", "seq": 1, "status": "recover"}),
        ]
        race = [f.result() for f in futs]
    ok = [b for st, b in race if st == 200]
    conf = [st for st, _ in race if st == 409]
    check("same-seq conflicting race: one accepted, one 409",
          len(ok) == 1 and len(conf) == 1, str(race))

    # 5d: parallel graph replacements: every observed revision is a fully
    # committed graph; no mixed node/edge sets.
    alt_graphs = [
        {"version": f"g{i}", "services": [
            {"name": f"S{j}", "dependencies": [f"S{j-1}"] if j else []}
            for j in range(i + 1)
        ]}
        for i in range(1, 4)
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(request, "POST", "/graph", g) for g in alt_graphs for _ in range(2)]
        replacements = [f.result() for f in futs]
    check("all parallel replacements accepted", all(st == 200 for st, _ in replacements),
          str(replacements))
    status, graph = request("GET", "/graph")
    names = sorted(s["name"] for s in graph["services"])
    expected = sorted(
        s["name"]
        for s in next(g for g in alt_graphs if g["version"] == graph["version"])["services"]
    )
    check("final graph internally consistent", names == expected, str(graph))

    # 5e: replace + query interleaving: every alerts snapshot must be
    # internally consistent with exactly one committed revision.
    with ThreadPoolExecutor(max_workers=6) as pool:
        writer = [pool.submit(request, "POST", "/graph", g) for g in alt_graphs for _ in range(3)]
        reader = [pool.submit(request, "GET", "/alerts") for _ in range(30)]
        for f in writer:
            f.result()
        reads = [f.result() for f in reader]

    consistent = True
    for st, body in reads:
        if st != 200:
            consistent = False
            break
        nodes = set(body["services"])
        classified = (
            set(body["down_services"])
            | set(body["unreported_services"])
            | set(body["healthy_services"])
        )
        action = {f["service"] for f in body["actionable_faults"]}
        supp = {f["service"] for f in body["suppressed_faults"]}
        if classified != nodes:
            consistent = False  # every node belongs to exactly one class
        if action | supp != set(body["down_services"]) or action & supp:
            consistent = False  # every down node is either actionable or suppressed
    check(
        "every concurrent read is a consistent single-revision snapshot",
        consistent,
        str(reads[:2]),
    )


def test_environment_isolation() -> None:
    print("[T6] environment isolation, credentials, default fallback")
    reset()
    reset_default_probe = request("POST", "/admin/reset")
    check("unauthenticated reset still targets default", reset_default_probe[0] == 200,
          str(reset_default_probe))

    status, alpha = create_env("alpha")
    check("environment creation returns token once",
          status == 201 and alpha.get("token", "").startswith("env_"), str(alpha))
    status, beta = create_env("beta")
    check("second environment creation", status == 201, str(beta))
    status, dup = create_env("alpha")
    check("duplicate environment name -> 409", status == 409, str(dup))
    ta, tb = alpha["token"], beta["token"]

    status, me = request("GET", "/environments/me", token=ta)
    check("token resolves to its own environment",
          status == 200 and me["name"].startswith("alpha-") and me["is_default"] is False,
          str(me))
    check("token is not echoed by any read endpoint", "token" not in me, str(me))

    # Same-named services in two environments.
    for token, tag in ((ta, "a"), (tb, "b")):
        status, body = request("POST", "/graph", GRAPH_V1, token=token)
        check(f"graph accepted in env {tag}", status == 200 and body["revision"] == 1,
              str(body))
    status, body = request("POST", "/reports",
                           {"service": "D", "seq": 1, "status": "fault"}, token=ta)
    check("fault in alpha applied", status == 200 and body["applied"], str(body))
    status, body = request("POST", "/reports",
                           {"service": "D", "seq": 1, "status": "recover"}, token=tb)
    check("different content at same seq in beta is independent",
          status == 200 and body["applied"], str(body))
    # Replaying alpha's seq 1 fault in beta must not affect, and vice versa.
    status, body = request("POST", "/reports",
                           {"service": "D", "seq": 1, "status": "recover"}, token=ta)
    check("same seq different content within alpha still conflicts", status == 409,
          str(body))

    _, alerts_a = request("GET", "/alerts", token=ta)
    _, alerts_b = request("GET", "/alerts", token=tb)
    check("alpha sees D down", alerts_a["down_services"] == ["D"], str(alerts_a))
    check("beta sees D up (its own seq 1 recover)", alerts_b["down_services"] == [],
          str(alerts_b))
    check("responses carry the environment identity",
          alerts_a["environment_name"] == me["name"]
          and alerts_b["environment_name"].startswith("beta-")
          and alerts_a["environment_name"] != alerts_b["environment_name"],
          str((alerts_a["environment_name"], alerts_b["environment_name"])))

    # Wrong credentials can neither read nor write; nothing falls back.
    status, body = request("GET", "/alerts", token="env_does_not_exist")
    check("unknown token read -> 401", status == 401, str(body))
    status, body = request("POST", "/graph", GRAPH_V1, token="env_does_not_exist")
    check("unknown token write -> 401", status == 401, str(body))
    status, body = request("POST", "/reports",
                           {"service": "D", "seq": 99, "status": "fault"},
                           token="env_does_not_exist")
    check("unknown token report -> 401", status == 401, str(body))
    status, body = request("GET", "/alerts", auth="Bearer env_does_not_exist")
    check("unknown bearer -> 401", status == 401, str(body))
    status, body = request("GET", "/alerts", auth="Basic abc")
    check("malformed authorization -> 401 (not default fallback)", status == 401,
          str(body))
    status, body = request("GET", "/alerts", token="")
    check("blank token header -> 401 (not default fallback)", status == 401,
          str(body))
    status, body = request("GET", "/alerts", token="   ")
    check("whitespace token header -> 401 (not default fallback)", status == 401,
          str(body))
    _, after = request("GET", "/alerts", token=ta)
    check("rejected credentials left alpha untouched", after == alerts_a, str(after))

    # Bearer header is an accepted alias for the same token.
    status, body = request("GET", "/graph", auth=f"Bearer {ta}")
    check("bearer token reads alpha graph", status == 200 and body["version"] == "v1",
          str(body))

    # Reset only clears its own environment and keeps the token valid.
    status, body = request("POST", "/admin/reset", token=ta)
    check("reset reports its environment",
          status == 200 and body["environment_name"] == me["name"], str(body))
    status, _ = request("GET", "/alerts", token=ta)
    check("alpha is empty after its reset", status == 409)
    status, body = request("GET", "/alerts", token=tb)
    check("beta survives alpha's reset", status == 200 and body["services"] == ["A", "B", "C", "D", "X", "Y"],
          str(body))
    status, body = request("POST", "/graph", GRAPH_V1, token=ta)
    check("alpha token still valid after reset", status == 200, str(body))

    # Default environment remains reachable without any credential.
    status, body = request("POST", "/graph", GRAPH_V1)
    check("unauthenticated write still uses default", status == 200
          and body["environment_id"] == "default", str(body))
    status, body = request("GET", "/alerts")
    check("unauthenticated read still uses default", status == 200
          and body["environment_name"] == "default", str(body))
    # Default environment and tokens are separate namespaces.
    status, body = request("GET", "/alerts", token=ta)
    check("alpha still empty after default write", status == 200
          and body["services"] == ["A", "B", "C", "D", "X", "Y"]
          and body["down_services"] == [], str(body))


def test_environment_concurrency() -> None:
    print("[T7] cross-environment concurrency: same names, independent snapshots")
    reset()
    _, alpha = create_env("conc-alpha")
    _, beta = create_env("conc-beta")
    ta, tb = alpha["token"], beta["token"]

    graph_a = {
        "version": "alpha-g",
        "services": [
            {"name": "A", "dependencies": ["B"]},
            {"name": "B", "dependencies": []},
        ],
    }
    graph_b = {
        "version": "beta-g",
        "services": [
            {"name": "A", "dependencies": []},
            {"name": "B", "dependencies": ["A"]},
            {"name": "C", "dependencies": ["B"]},
        ],
    }
    request("POST", "/graph", graph_a, token=ta)
    request("POST", "/graph", graph_b, token=tb)

    def work(token: str, seq: int):
        out = []
        out.append(request("POST", "/reports",
                           {"service": "A", "seq": seq, "status": "fault"}, token=token))
        out.append(request("GET", "/alerts", token=token))
        out.append(request("POST", "/graph", graph_a if token == ta else graph_b,
                           token=token))
        out.append(request("GET", "/alerts", token=token))
        return out

    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = []
        for i in range(6):
            futs.append(pool.submit(work, ta, 10 + i))
            futs.append(pool.submit(work, tb, 10 + i))
        results = [f.result() for f in futs]

    consistent = True
    detail = ""
    stale_ok = True
    for batch in results:
        for status, body in batch:
            # Reports racing within one environment may legitimately lose as
            # stale (409); graph/accepted/report/read calls must otherwise pass.
            if status == 409 and "stale report" in body.get("detail", ""):
                continue
            if status != 200:
                consistent = False
                detail = f"unexpected status {status}: {body}"
                break
        for status, body in batch:
            if "environment_name" not in body:
                continue
            nodes = set(body["services"])
            classified = (set(body["down_services"])
                          | set(body["unreported_services"])
                          | set(body["healthy_services"]))
            action = {f["service"] for f in body["actionable_faults"]}
            supp = {f["service"] for f in body["suppressed_faults"]}
            is_alpha = body["environment_name"].startswith("conc-alpha-")
            expected_version = "alpha-g" if is_alpha else "beta-g"
            if is_alpha:
                expected_nodes = {"A", "B"}
            else:
                expected_nodes = {"A", "B", "C"}
            if (classified != nodes or action | supp != set(body["down_services"])
                    or action & supp or nodes != expected_nodes
                    or body["graph_version"] != expected_version):
                consistent = False
                detail = f"inconsistent snapshot: {body}"
        if not consistent:
            break
    check("each read is a consistent snapshot of its own environment", consistent, detail)

    # No environment ever sees the other's graph revision lineage or nodes.
    _, ga = request("GET", "/graph", token=ta)
    _, gb = request("GET", "/graph", token=tb)
    check("alpha graph has only alpha nodes",
          {s["name"] for s in ga["services"]} == {"A", "B"}, str(ga))
    check("beta graph has only beta nodes",
          {s["name"] for s in gb["services"]} == {"A", "B", "C"}, str(gb))
    check("revisions are per environment, both advanced independently",
          ga["revision"] > 1 and gb["revision"] > 1, str((ga["revision"], gb["revision"])))


def main() -> int:
    print(f"Self-test against {BASE_URL}\n")
    try:
        urllib.request.urlopen(BASE_URL + "/health", timeout=5)
    except Exception as exc:  # noqa: BLE001
        print(f"server not reachable: {exc}")
        return 2

    test_graph_validation()
    test_report_semantics()
    test_suppression()
    test_graph_replace_preserves_state()
    test_concurrency()
    test_environment_isolation()
    test_environment_concurrency()

    print(f"\n{'-' * 60}\nPASS={PASS} FAIL={FAIL}")
    if FAIL:
        print("Failures:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
