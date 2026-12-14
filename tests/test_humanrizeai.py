"""Offline workflow tests using synthetic MCP responses and documents."""

import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from email.message import Message
from pathlib import Path
from unittest.mock import patch

base = Path(__file__).resolve().parent.parent
script = base / "scripts/humanize_batch.py"
spec = importlib.util.spec_from_file_location("skill", script)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Reply(io.BytesIO):
    def __init__(self, body=b"", mime="application/json", status=200):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = mime
        self.status = status


class Fake:
    def open(self, req, timeout):
        assert req.full_url == "https://mcp2.humanizeai.pro/mcp"
        obj = json.loads(req.data)
        assert obj["jsonrpc"] == "2.0"
        method = obj["method"]
        headers = {k.lower(): v for k, v in req.header_items()}
        if method != "initialize":
            assert headers["mcp-session-id"] == "testsession"
            assert headers["mcp-protocol-version"] == "2025-06-18"

        def rpc(result):
            return Reply(json.dumps({"jsonrpc": "2.0", "id": obj["id"], "result": result}).encode())

        if method == "initialize":
            if sim.get("no_service"):
                raise OSError("network down")
            r = rpc({"protocolVersion": "2025-06-18"})
            r.headers["Mcp-Session-Id"] = "testsession"
            return r
        if method == "notifications/initialized":
            assert "id" not in obj
            return Reply(status=202)
        if method == "tools/list":
            return rpc(
                {
                    "tools": []
                    if sim.get("no_tool")
                    else [{"name": "humanize_text", "inputSchema": {"properties": {"text": {}}}}]
                }
            )
        assert method == "tools/call" and obj["params"]["name"] == "humanize_text"
        text = obj["params"]["arguments"]["text"]
        assert list(obj["params"]["arguments"]) == ["text"]
        with sim["lock"]:
            i, n = sim["ids"][obj["id"]]
            assert sim["sources"][i] == text
            sim["requests"].append((i, n, text))
            sim["active"] += 1
            sim["peak"] = max(sim["peak"], sim["active"])
        try:
            if (i, n) in sim["limited"]:
                raise m.urllib.error.HTTPError(req.full_url, 429, "Rate limit", {}, None)
            if sim.get("delay") and i == 1:
                time.sleep(0.08)
            if sim.get("barrier") and i <= 10:
                sim["barrier"].wait(5)
            value = sim["outputs"][i][n - 1]
            return rpc(
                dict(structuredContent=dict(status="completed", originalText=text, humanizedText=value))
            )
        finally:
            with sim["lock"]:
                sim["active"] -= 1


def read(file):
    return json.loads(file.read_text(encoding="utf8"))


class Tests(unittest.TestCase):
    def setUp(self):
        global sim
        sim = dict(
            requests=[],
            outputs={},
            limited=set(),
            active=0,
            peak=0,
            ids={},
            sources={},
            lock=threading.Lock(),
        )
        actual_fetch = m.fetch

        def fetch(client, dest, source, item):
            i = item["index"]
            sim["sources"][i] = source
            sim["ids"][item["request_id"]] = (i, item["version"])
            return actual_fetch(client, dest, source, item)

        for p in (
            patch.object(m.urllib.request, "build_opener", return_value=Fake()),
            patch.object(m, "fetch", fetch),
        ):
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.j = self.root / "job"
        self.r = self.j / "review"
        self.target = self.root / "output.tex"

    def cmd(self, command, *args):
        f = io.StringIO()
        with (
            redirect_stdout(f),
            patch.object(sys, "argv", [str(script), command, "--job", str(self.j), *map(str, args)]),
        ):
            m.main()
        return f.getvalue()

    def status(self, phase):
        status = json.loads(self.cmd("status"))
        self.assertEqual(status["phase"], phase)
        return status

    def make(self, src, outputs):
        sim["outputs"] = outputs
        inp = self.root / "test.tex"
        inp.write_text(src, encoding="utf8")
        self.cmd("prepare", "--input", inp)

    def grade(self, grades, best=None, apply=True):
        n = self.status("quality_required")["round"]
        obj = read(self.j / f"quality/round-{n}-template.json")
        self.assertEqual(obj["round"], n)
        self.assertEqual([row["index"] for row in obj["batches"]], list(grades))
        for row in obj["batches"]:
            i = row["index"]
            self.assertEqual(row["candidate"], sim["outputs"][i][n - 1])
            self.assertEqual([v["text"] for v in row["previous"]], sim["outputs"][i][: n - 1])
            row.update(grade=grades[i], reason=f"Fixture grade for batch {i} v{n}")
            if best and i in best:
                row.update(
                    best_version=best[i],
                    comparison="Compare V1 through V3, the selected one requires the smallest repair.",
                )
        if apply:
            self.apply(obj)
        return obj

    def apply(self, report):
        f = self.root / "quality.json"
        m.save(f, report)
        return self.cmd("quality-apply", "--report", f)

    def review(self):
        self.status("review_required")
        self.cmd("review-prepare")
        report = read(self.r / "report-template.json")
        report.update(
            summary="Synthetic quality workflow exercise", checks=dict.fromkeys(report["checks"], True)
        )
        return report

    def edit(self, old, new, grade="B", category="grammar"):
        return dict(
            grade=grade,
            category=category,
            before=old,
            after=new,
            reason="Restore grammar.",
            evidence="Source phrase.",
            reader_impact="Agreement error",
            introduced_by_service=True,
            certain_error=True,
            material_impact=True,
            necessity_rechecked=True,
            structure_changed=False,
        )

    def save_review(self, report):
        file = self.root / "author.json"
        m.save(file, report)
        self.cmd("review-apply", "--report", file)

    def finish(self):
        draft = m.read_text_exact(self.r / "corrected-draft.txt")
        self.cmd("review-complete", "--confirmed-sha256", m.digest(draft), "--note", "Synthetic control")

    def export(self):
        self.cmd("export", "--output", self.target)

    def test_full_three_rounds(self):
        srcs = [
            "The ratio was 7.",
            "Costs fell by 20%.",
            "Five firms participated.",
            "Reviews help.",
            "Yields rose.",
            "No change.",
        ]
        src = "  " + "\n\n".join(srcs) + "\n"
        resp = {
            1: ["It was 7."],
            2: ["Costs rose by 20%.", "Costs dropped by 20%."],
            3: ["Five firms participates.", "Six firms joined.", "Five firms took part."],
            4: ["Reviews hurts.", "Reviews helps.", "Reviews hurt.", "Review hlep."],
            5: ["Yields fell.", "Yields drop.", "Yields increased."],
            6: ["No change."],
        }
        self.make(src, resp)
        sim["delay"] = True
        rounds = [
            {1: "C", 2: "A", 3: "B", 4: "A", 5: "A", 6: "PASS"},
            {2: "PASS", 3: "A", 4: "B", 5: "A"},
            {3: "C", 4: "A", 5: "C"},
        ]
        for n, grades in enumerate(rounds, 1):
            st = self.status("mcp_processing")
            self.assertEqual(st["waiting_for_mcp"], list(grades))
            out = self.cmd("run", "--workers", 2)
            if n == 1:
                self.assertLess(out.index("Saved batch 2/6"), out.index("Saved batch 1/6"))
            with self.assertRaisesRegex(ValueError, "grading"):
                self.cmd("review-prepare")
            self.cmd("run")
            if n == 3:
                for selection in [None, 0, 4, 5, True]:
                    bad = self.grade(grades, {4: selection}, False)
                    with self.assertRaisesRegex(ValueError, "Compare all 3"):
                        self.apply(bad)
                bad = self.grade(grades, {4: 2}, False)
                bad["batches"][0]["comparison"] = " "
                with self.assertRaises(ValueError):
                    self.apply(bad)
            self.grade(grades, {4: 2} if n == 3 else None)
        self.cmd("run")
        self.assertCountEqual(
            sim["requests"], [(i, n, srcs[i - 1]) for n, g in enumerate(rounds, 1) for i in g]
        )
        st = self.status("review_required")
        self.assertEqual(st["versions_received"], 13)
        self.assertEqual(st["selected_versions"], {"1": 1, "2": 2, "3": 3, "4": 2, "5": 3, "6": 1})
        self.assertEqual(st["compared_batches"], [4])
        self.assertEqual(st["received_by_round"], [6, 4, 3])
        with self.assertRaises(ValueError):
            self.export()
        report = self.review()
        self.assertEqual(m.read_text_exact(self.r / "source.txt"), src)
        expected = (
            "  " + "\n\n".join([resp[i][n - 1] for i, n in enumerate([1, 2, 3, 2, 3, 1], 1)]) + "\n"
        )
        self.assertEqual(m.read_text_exact(self.r / "candidate-raw.txt"), expected)
        self.assertEqual(report["required_repairs"][0]["grade"], "B")
        with self.assertRaisesRegex(ValueError, "Batch 4"):
            self.save_review(report)
        report["edits"] = [self.edit("Reviews helps.", "Reviews help.", "C")]
        with self.assertRaisesRegex(ValueError, "only A/B"):
            self.save_review(report)
        report["edits"] = [self.edit("Reviews helps.", "Reviews help.", "A")]
        with self.assertRaisesRegex(ValueError, "Batch 4"):
            self.save_review(report)
        report["edits"] = [self.edit(expected, expected.replace("No change", "Changed"))]
        with self.assertRaisesRegex(ValueError, "Batch 4"):
            self.save_review(report)
        report["edits"] = []
        report["unresolved"] = ["Unclear issue left in V2"]
        self.save_review(report)
        self.status("review_blocked")
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            self.finish()
        report.update(unresolved=[], edits=[self.edit("Reviews helps.", "Reviews help.")])
        self.save_review(report)
        self.status("final_reread_required")
        with self.assertRaisesRegex(ValueError, "not confirmed"):
            self.export()
        self.finish()
        self.status("ready_to_export")
        self.export()
        self.assertEqual(
            m.read_text_exact(self.target), expected.replace("Reviews helps", "Reviews help")
        )
        done = self.status("complete")
        self.assertTrue(done["workflow_complete"])
        self.assertEqual(done["compared_batches"], [4])
        self.assertNotIn("needs_local_repair", done)
        self.assertEqual(read(self.r / "change-summary.json")["edit_count"], 1)
        data = read(self.j / "job.json")
        data["chunks"][3]["versions"][0]["text"] = "unreported change"
        m.save(self.j / "job.json", data)
        self.status("review_invalid")
        with self.assertRaisesRegex(ValueError, "selection"):
            self.export()

    def test_v1_pass_c_and_latex(self):
        s = r"Costs fell by 10\%~\cite{liu}."
        self.make(s, {1: [s]})
        self.cmd("run")
        self.grade({1: "C"})
        report = self.review()
        self.save_review(report)
        self.finish()
        self.export()
        self.assertEqual(m.read_text_exact(self.target), s)
        self.cmd("run")
        self.assertEqual(len(sim["requests"]), 1)

    def test_ten_workers_first_success_and_three_way_selection(self):
        inputs = [f"Paragraph {i}." for i in range(1, 25)]
        outputs = {i: [f"v{n} text for paragraph {i}." for n in range(1, 4)] for i in range(1, 25)}
        self.make("\n\n".join(inputs), outputs)
        expected = {i: min(i, 3) if i <= 3 else ((i - 4) % 3) + 1 for i in range(1, 25)}
        for n in range(1, 4):
            self.cmd("run")
            self.assertLessEqual(sim["peak"], 10)
            self.grade(
                {i: ("PASS" if n == i else "A") for i in range(n, 25)},
                {i: expected[i] for i in range(4, 25)} if n == 3 else None,
            )
        st = self.status("review_required")
        self.assertEqual(st["received_by_round"], [24, 23, 22])
        self.assertEqual(st["selected_versions"], {str(i): v for i, v in expected.items()})
        self.assertEqual(st["compared_batches"], list(range(4, 25)))
        self.assertEqual(len(sim["requests"]), 69)
        self.assertTrue(all(text == inputs[i - 1] for i, n, text in sim["requests"]))
        self.review()
        self.assertEqual(
            m.read_text_exact(self.r / "candidate-raw.txt"),
            "\n\n".join(outputs[i][v - 1] for i, v in expected.items()),
        )

    def test_identical_output_is_valid_with_new_request_id(self):
        self.make("Old input.", {1: ["Same text.", "Same text."]})
        self.cmd("run")
        self.grade({1: "A"})
        self.cmd("run")
        self.grade({1: "PASS"})
        self.assertEqual(len(sim["ids"]), 2)
        self.assertEqual(self.status("review_required")["versions_received"], 2)

    def test_latex_reference_and_escape_repair(self):
        source = r"The cost fell by 25\%~\cite{pilot}." + "\n\nSecond.\n\nThird.\n\nFourth."
        good = source.replace("The cost fell", "Costs decreased")
        raw = good.replace(r"25\%", "25%").replace("pilot", "p1lot")
        _, chunks = m.split_text(raw)
        self.make(source, {c["index"]: [c["input"]] * 4 for c in chunks})
        for n in range(1, 4):
            self.cmd("run")
            self.grade(
                {1: "A", 2: "C", 3: "PASS", 4: "PASS"} if n == 1 else {1: "A"},
                {1: 1} if n == 3 else None,
            )
        report = self.review()
        report["edits"] = [
            self.edit("p1lot", "pilot", "A", "reference"),
            self.edit("25%", r"25\%", "A", "context"),
        ]
        self.save_review(report)
        self.finish()
        self.export()
        self.assertEqual(m.read_text_exact(self.target), good)

    def test_bad_grades_stale_and_duplicate(self):
        self.make("First.\n\nSecond.", {1: ["One.", "One again."], 2: ["Two."]})
        self.cmd("run")
        obj = self.grade({1: "B", 2: "PASS"}, apply=False)
        for fields in [
            dict(grade=""),
            dict(reason=" "),
            dict(candidate="fake"),
            dict(best_version=1),
            dict(previous=["fake"]),
            dict(index=2),
            dict(source="Wrong."),
        ]:
            bad = deepcopy(obj)
            bad["batches"][0].update(fields)
            with self.assertRaises(ValueError):
                self.apply(bad)
        with self.assertRaises(ValueError):
            self.apply(dict(obj, batches=obj["batches"][:1]))
        self.status("quality_required")
        self.apply(obj)
        with self.assertRaises(ValueError):
            self.apply(obj)
        self.cmd("run")
        with self.assertRaises(ValueError):
            self.apply(obj)
        self.grade({1: "PASS"})
        self.status("review_required")

    def test_limited_and_resume(self):
        self.make("First.\n\nSecond.\n\nThird.", {1: ["One.", "New."], 2: ["Two."], 3: ["Three."]})
        sim["limited"] = {(1, 1)}
        sim["barrier"] = None
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.cmd("run", "--workers", 1)
        st = self.status("mcp_processing")
        self.assertEqual(st["waiting_for_grade"], [])
        self.assertEqual(st["inflight"]["1"]["version"], 1)
        self.assertEqual(len(sim["requests"]), 1)
        with self.assertRaises(ValueError):
            self.cmd("quality-prepare")
        with self.assertRaisesRegex(RuntimeError, "Unresolved"):
            self.cmd("run")
        self.assertEqual(len(sim["requests"]), 1)
        sim["limited"] = set()
        with self.assertRaisesRegex(ValueError, "match"):
            self.cmd("retry", "--index", 1, "--version", 2, "--confirmed-no-result")
        self.cmd("retry", "--index", 1, "--version", 1, "--confirmed-no-result")
        self.cmd("run")
        self.grade({1: "A", 2: "C", 3: "PASS"})
        self.cmd("run")
        self.grade({1: "PASS"})
        self.assertCountEqual(
            [(i, n) for i, n, _ in sim["requests"]], [(1, 1), (1, 1), (2, 1), (3, 1), (1, 2)]
        )

    def test_technical_failure_limit(self):
        self.make("First.", {1: ["One."]})
        sim["limited"] = {(1, 1)}
        for attempt in (1, 2):
            with self.assertRaisesRegex(RuntimeError, "429"):
                self.cmd("run")
            if attempt == 1:
                self.cmd("retry", "--index", 1, "--version", 1, "--confirmed-no-result")
            else:
                with self.assertRaisesRegex(ValueError, "Two-submission"):
                    self.cmd("retry", "--index", 1, "--version", 1, "--confirmed-no-result")
        self.assertEqual(len(sim["requests"]), 2)

    def test_lost_connection_and_missing_tool(self):
        self.make("First.\n\nSecond.", {1: ["One."], 2: ["Two."]})
        for key in ["no_service", "no_tool"]:
            sim[key] = True
            with self.assertRaises(RuntimeError):
                self.cmd("run", "--workers", 2)
            self.assertEqual(sim["requests"], [])
            self.assertFalse(self.status("mcp_processing")["inflight"])
            self.assertEqual([c["attempts"] for c in read(self.j / "job.json")["chunks"]], [0, 0])
            sim[key] = False
        self.cmd("run")
        self.grade({1: "C", 2: "PASS"})

    def test_inflight_error_drains_other_requests(self):
        self.make("One.\n\nTwo.\n\nThree.", {1: ["A"], 2: ["B"], 3: ["C"]})
        sim["delay"] = True
        sim["limited"] = {(2, 1)}
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.cmd("run", "--workers", 2)
        self.assertEqual(self.status("mcp_processing")["waiting_for_grade"], [1])
        self.assertEqual(len(sim["requests"]), 2)
        self.cmd("retry", "--index", 2, "--version", 1, "--confirmed-no-result")
        sim["limited"] = set()
        self.cmd("run")
        self.assertEqual(len(sim["requests"]), 4)

    def test_receipt_crash_and_recovery(self):
        self.make("One.", {1: ["Output."]})
        with patch.object(m, "recover", side_effect=RuntimeError("simulated crash")):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.cmd("run")
        f = next((self.j / "mcp").glob("*.json"))
        blob = read(f)
        for k, v in [
            ("output", "edited"),
            ("request_id", "bad"),
            ("version", 2),
            ("input_sha256", "wrong"),
        ]:
            m.save(f, {**blob, k: v})
            with self.assertRaisesRegex(RuntimeError, "receipt"):
                self.cmd("run")
        m.save(f, blob)
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.cmd("retry", "--index", 1, "--version", 1, "--confirmed-no-result")
        sim["no_service"] = True
        self.cmd("run")
        self.assertEqual(len(sim["requests"]), 1)
        self.grade({1: "PASS"})

    def test_exact_ten_workers(self):
        self.make("\n\n".join(f"Line {i}." for i in range(20)), {n: [str(n)] for n in range(1, 21)})
        for n in [0, 11]:
            with self.assertRaisesRegex(RuntimeError, "between"):
                self.cmd("run", "--workers", n)
        sim["barrier"] = threading.Barrier(10)
        self.cmd("run")
        self.assertEqual(sim["peak"], 10)
        self.assertEqual(len(sim["ids"]), 20)

    def test_sse(self):
        blob = b': keepalive\n\nevent: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\ndata: {"jsonrpc":"2.0","id":"ok",\r\ndata: "result":{"status":"ok"}}\r\n\r\nignored'
        self.assertEqual(
            m.read_rpc(Reply(blob, "text/event-stream"), "ok", time.monotonic() + 5), {"status": "ok"}
        )
        with self.assertRaisesRegex(RuntimeError, "mismatch"):
            m.read_rpc(Reply(blob, "text/event-stream"), "not-ok", time.monotonic() + 5)
        with self.assertRaises(TimeoutError):
            m.read_rpc(Reply(blob, "text/event-stream"), "ok", 0)

    def test_rpc_errors(self):
        for payload in [
            {"id": "test", "result": {}},
            {"id": "test", "jsonrpc": "2.0", "error": {"code": -32600}},
            {"id": "wrong", "jsonrpc": "2.0", "result": {}},
        ]:
            with self.assertRaises(RuntimeError):
                m.read_rpc(Reply(json.dumps(payload).encode()), "test", time.monotonic() + 2)
        with self.assertRaisesRegex(RuntimeError, "redirected"):
            m.FixedEndpoint().redirect_request(None, None, 301, None, None, "https://example.org/")

    def test_invalid_content(self):
        valid = dict(status="completed", originalText="x", humanizedText="y")
        for bad in [
            dict(status="pending"),
            dict(originalText="z"),
            dict(humanizedText=" "),
            dict(error="error"),
            dict(humanizedText=123),
        ]:
            with self.assertRaises(RuntimeError):
                m.validated_text({"structuredContent": {**valid, **bad}}, "x")
        with self.assertRaises(RuntimeError):
            m.validated_text({"structuredContent": valid, "isError": True}, "x")

    def test_doctor_no_network(self):
        sim["no_service"] = True
        self.assertFalse(json.loads(self.cmd_doctor())["service_tested"])
        with self.assertRaises(RuntimeError):
            m.doctor(True)

    def cmd_doctor(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            m.doctor()
        return buf.getvalue()

    def test_legacy(self):
        self.make("Old first.\n\nOld second.", {1: ["Old result."], 2: ["Other output."]})
        data = read(self.j / "job.json")
        data.update(version=1, review={"version": 2})
        for c in data["chunks"]:
            for k in ("versions", "selected", "comparison"):
                del c[k]
        data["chunks"][0].update(output="Old result.", attempts=1)
        m.save(self.j / "job.json", data)
        self.status("mcp_processing")
        self.cmd("run")
        self.assertEqual(sim["requests"], [(2, 1, "Old second.")])
        self.grade({1: "PASS", 2: "C"})
        report = self.review()
        with self.assertRaisesRegex(ValueError, "v3"):
            self.save_review(dict(report, version=2))
        self.save_review(report)
        self.finish()
        self.export()
        self.status("complete")

    def test_manual_lock_duplicate_and_wrong_version(self):
        self.make("Original.", {1: ["One.", "Two."]})
        f = self.root / "result"
        f.write_text("One.")

        def accept(n):
            self.cmd("accept", "--index", 1, "--version", n, "--text-file", f)

        (self.j / "run.lock").write_text("1234")
        with self.assertRaisesRegex(ValueError, "runner"):
            accept(1)
        (self.j / "run.lock").unlink()
        with self.assertRaisesRegex(ValueError, "legacy"):
            accept(1)
        data = read(self.j / "job.json")
        data.pop("transport")
        data["pending"] = {"index": 1, "version": 1}
        data["chunks"][0]["attempts"] = 1
        m.save(self.j / "job.json", data)
        with self.assertRaisesRegex(RuntimeError, "Unresolved"):
            self.cmd("run")
        self.assertEqual(len(sim["requests"]), 0)
        with self.assertRaisesRegex(ValueError, "Wrong version"):
            accept(2)
        accept(1)
        with self.assertRaises(ValueError):
            accept(1)
        self.cmd("quality-prepare")
        self.grade({1: "A"})
        self.cmd("run")
        self.grade({1: "C"})
        self.status("review_required")

    def test_single_fix_selects_and_preserves_but_must_repair(self):
        self.make(
            "A.\n\nThe results show an effect.\n\nCosts fell.",
            {1: ["OK."], 2: ["The results shows an effect."], 3: ["Costs rose."]},
        )
        self.cmd("run")
        doc = self.grade({1: "C", 2: "B", 3: "A"}, apply=False)
        doc["batches"][1].update(single_fix=dict(before="shows", after="show", category="grammar"))
        doc["batches"][2].update(single_fix=dict(before="rose", after="fell", category="fact"))
        self.apply(doc)
        self.cmd("run")
        st = self.status("review_required")
        self.assertEqual(len(sim["requests"]), 3)
        self.assertEqual(st["single_word_repairs"], [2, 3])
        self.assertEqual(st["compared_batches"], [])
        self.assertEqual(st["max_versions"], 3)
        report = self.review()
        raw = m.read_text_exact(self.r / "candidate-raw.txt")
        self.assertEqual(raw, "OK.\n\nThe results shows an effect.\n\nCosts rose.")
        self.assertEqual([e["start"] for e in report["edits"]], [raw.index("shows"), raw.index("rose")])
        with self.assertRaises(ValueError):
            self.save_review(report)
        for e in report["edits"]:
            e.update(
                evidence="Source",
                reader_impact="Test issue",
                introduced_by_service=True,
                certain_error=True,
                material_impact=True,
                necessity_rechecked=True,
            )
        bad = deepcopy(report)
        bad["edits"][0]["after"] = "demonstrate"
        with self.assertRaisesRegex(ValueError, "single-word repair"):
            self.save_review(bad)
        self.save_review(report)
        self.finish()
        self.export()
        self.assertEqual(
            m.read_text_exact(self.target), "OK.\n\nThe results show an effect.\n\nCosts fell."
        )

    def test_one_word_only(self):
        self.assertTrue(m.one_word_change("预测数直。", "预测数值。"))
        self.assertFalse(m.one_word_change("指标没有增加。", "条件发生变化。"))
        for a, b in [
            ("shows", "show"),
            ("completedd", "completed"),
            ("a trial", "the trial"),
            ("one two", "two"),
            ("x the the y", "x the y"),
            ("x result", "x a result"),
            ("a test", "a test case"),
            ("an old study", "an older study"),
        ]:
            self.assertTrue(m.one_word_change(a, b), (a, b))
        for a, b in [
            ("not true", "possibly false"),
            ("x", "x"),
            ("2", "3"),
            ("word!", "word."),
            ("x y", "x+y"),
            ("a student", "students"),
            ("new item", "an old item"),
        ]:
            self.assertFalse(m.one_word_change(a, b), (a, b))

    def test_invalid_single_fix(self):
        self.make("Study.", {1: ["One test, one more test."]})
        self.cmd("run")
        obj = self.grade({1: "B"}, apply=False)
        for grade, before, after in [
            ("B", "test", "trial"),
            ("B", "one more", "two new"),
            ("C", "One", "A"),
            ("B", "missing", "here"),
            ("B", "One", "One!"),
        ]:
            d = deepcopy(obj)
            d["batches"][0].update(
                grade=grade, single_fix=dict(before=before, after=after, category="grammar")
            )
            with self.assertRaises(ValueError):
                self.apply(d)
        obj["batches"][0].update(
            single_fix=dict(before="test", after="trial", category="terminology", start=4)
        )
        self.apply(obj)
        self.assertEqual(self.status("review_required")["single_word_repairs"], [1])

    def test_v2_fix_with_other_batch_on_v3(self):
        self.make(
            "Study.\n\nFindings.", {1: ["First.", "Second.", "Third."], 2: ["Error.", "A resullt."]}
        )
        self.cmd("run")
        self.grade({1: "A", 2: "A"})
        self.cmd("run")
        data = self.grade({1: "A", 2: "B"}, apply=False)
        data["batches"][1]["single_fix"] = dict(before="resullt", after="result", category="spelling")
        self.apply(data)
        self.cmd("run")
        self.grade({1: "C"})
        self.assertCountEqual([t[:2] for t in sim["requests"]], [(1, 1), (2, 1), (1, 2), (2, 2), (1, 3)])
        self.assertEqual(self.status("review_required")["selected_versions"], {"1": 3, "2": 2})

    def test_old_four_and_queued_round(self):
        self.make("Text.", {1: ["1", "2", "3"]})
        self.cmd("run")
        self.grade({1: "A"})
        self.cmd("run")
        self.grade({1: "B"})
        self.cmd("run")
        job = read(self.j / "job.json")
        job["version"] = 2
        c = job["chunks"][0]
        c["versions"].append(dict(version=3, grade="A", text="3", attempts=1, reason="bad"))
        c.update(output=None, attempts=0)
        # If a fourth attempt was already submitted, do not discard its result.
        submitted = deepcopy(job)
        submitted["chunks"][0].update(output="Fourth result.", attempts=1)
        m.save(self.j / "job.json", submitted)
        self.assertEqual(self.status("quality_required")["max_versions"], 4)
        # Otherwise compare the three available results without another call.
        m.save(self.j / "job.json", job)
        self.cmd("run")
        self.assertEqual(len(sim["requests"]), 3)
        self.grade({1: "A"}, {1: 2})
        self.assertEqual(self.status("review_required")["max_versions"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
