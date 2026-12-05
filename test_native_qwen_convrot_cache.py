import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import torch

from image_benchmark_capture import CHILD_FLAG, Capture
from native_qwen_convrot_cache import BUDGET_ENV, MIB, ConvRotStepProbe, experiment_budget
from native_qwen_recipe import NATIVE_PROFILE


class CpuLinear(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.register_buffer("weight", torch.tensor([[2, -3], [4, 7]], dtype=torch.int8))
        self.register_buffer("weight_scale", torch.tensor(0.25, dtype=torch.bfloat16))
        self.register_buffer("convrot_hadamard", torch.tensor([[0.75, 0.75], [0.75, -0.75]]))
        self.register_buffer("bias", torch.tensor([1, -1], dtype=torch.bfloat16))
        self.convrot_groupsize = 2
        self.lora_deltas = self.weight_function = self.bias_function = ()
        self.preparations = 0
        self.fail_once = False

    def _prepare_dequant_operand(self, dtype, device, *, deltas=None):
        self.preparations += 1
        if self.fail_once:
            self.fail_once = False
            raise torch.OutOfMemoryError("synthetic CPU fixture")
        weight = (self.weight.to(dtype) * self.weight_scale) @ self.convrot_hadamard.to(dtype)
        return weight, self.bias, dtype

    def forward(self, x):
        weight, bias, dtype = self._prepare_dequant_operand(x.dtype, x.device, deltas=())
        return torch.nn.functional.linear(x.to(dtype), weight, bias)


class ConvRotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(torch.cuda, "_lazy_init", side_effect=AssertionError("CPU only")))
        self.layer = CpuLinear()
        self.other = CpuLinear()
        self.dit = SimpleNamespace(module=torch.nn.ModuleList([self.layer, self.other]), effective_revision=1,
                                   is_streaming=False)
        self.free = 1000
        times = iter(range(0, 100_000_000, 1_000_000))
        self.probe = ConvRotStepProbe(torch, self.dit, "cpu", 12, 100, lambda: self.free,
                                     clock=lambda: next(times))
        self.x = torch.tensor([[0.125, -1.5]], dtype=torch.bfloat16)

    def test_environment_requires_new_node_and_isolated_benchmark(self):
        req = {"qwenNativeProfile": NATIVE_PROFILE}
        env = {CHILD_FLAG: "1", BUDGET_ENV: "512"}
        self.assertEqual(experiment_budget(req, env, NATIVE_PROFILE, CHILD_FLAG), 512 * MIB)
        self.assertEqual(experiment_budget(req, {**env, BUDGET_ENV: "0"}, NATIVE_PROFILE, CHILD_FLAG), 0)
        self.assertIsNone(experiment_budget({}, env, NATIVE_PROFILE, CHILD_FLAG))
        self.assertIsNone(experiment_budget(req, {BUDGET_ENV: "256"}, NATIVE_PROFILE, CHILD_FLAG))
        for invalid in ("", "513", "many", "-1"):
            self.assertIsNone(experiment_budget(req, {**env, BUDGET_ENV: invalid}, NATIVE_PROFILE, CHILD_FLAG))

    def test_forty_steps_preserve_bfloat16_and_obey_budget(self):
        expected = [(self.layer(self.x + i), self.other(self.x - i)) for i in range(40)]
        self.layer.preparations = self.other.preparations = 0
        with self.probe.install(CpuLinear):
            self.probe.on_start(40)
            for i, (left, right) in enumerate(expected):
                self.assertTrue(torch.equal(self.layer(self.x + i), left))
                self.assertTrue(torch.equal(self.other(self.x - i), right))
                self.probe.on_step(i, 40, self.x, None, None)
            self.probe.on_end()
        self.assertNotIn("_prepare_dequant_operand", vars(self.layer))
        self.assertEqual((self.layer.preparations, self.other.preparations, self.probe.bytes), (1, 40, 0))
        receipt = self.probe.receipt(True)
        self.assertTrue(receipt["complete"])
        self.assertEqual(receipt["peak_retained_bytes"], 12)
        self.assertEqual(len(receipt["steps"]), 40)
        self.assertEqual(receipt["steps"][0]["counts"], {"misses": 2, "stores": 1})
        for row in receipt["steps"][1:]:
            self.assertEqual(row["counts"], {"cross_step_hits": 1, "misses": 1})
            self.assertEqual(row["fallbacks"], {"budget": 1})
            self.assertEqual(row["wall_interval_ms"], 1.0)
            self.assertIsNone(row["cuda_stream_interval_ms"])

    def test_tensor_mutation_reprepares_and_headroom_drops_cached_operand(self):
        with self.probe.install(CpuLinear):
            self.probe.on_start(3)
            initial = self.layer(self.x)
            self.probe.on_step(0, 3, self.x, None, None)
            self.layer.weight_scale.mul_(2)
            self.assertFalse(torch.equal(self.layer(self.x), initial))
            self.probe.on_step(1, 3, self.x, None, None)
            self.free = 50
            expected = CpuLinear()
            expected.weight_scale.mul_(2)
            self.assertTrue(torch.equal(self.layer(self.x), expected(self.x)))
            self.probe.on_step(2, 3, self.x, None, None)
        rows = self.probe.receipt(True)["steps"]
        self.assertEqual(rows[1]["counts"]["invalidations"], 1)
        self.assertEqual(rows[2]["fallbacks"], {"headroom": 1})
        self.assertEqual(rows[2]["retained_bytes"], 0)

    def test_revision_and_streaming_disable_reuse(self):
        for change, reason in (("effective_revision", "weight_revision"), ("is_streaming", "streaming")):
            probe = ConvRotStepProbe(torch, self.dit, "cpu", 12, 100, lambda: self.free)
            with probe.install(CpuLinear):
                probe.on_start(2)
                self.layer(self.x)
                probe.on_step(0, 2, self.x, None, None)
                previous = getattr(self.dit, change)
                setattr(self.dit, change, previous + 1 if change == "effective_revision" else True)
                self.layer(self.x)
                probe.on_step(1, 2, self.x, None, None)
                setattr(self.dit, change, previous)
            self.assertEqual(probe.receipt(True)["steps"][1]["fallbacks"], {reason: 1})

    def test_oom_clears_retained_operands_and_retries_original(self):
        with self.probe.install(CpuLinear):
            self.probe.on_start(1)
            self.layer(self.x)
            self.other.fail_once = True
            self.assertTrue(torch.equal(self.other(self.x), self.layer(self.x)))
            self.probe.on_step(0, 1, self.x, None, None)
        row = self.probe.receipt(True)["steps"][0]
        self.assertEqual(row["fallbacks"], {"budget": 1, "allocation_retry": 2})
        self.assertEqual(self.other.preparations, 2)
        self.assertEqual(row["retained_bytes"], 0)

    def test_step_timer_excludes_previous_progress_and_reads_events_at_receipt(self):
        readings = iter([0, 2_000_000, 102_000_000, 105_000_000])
        events = iter(range(4))

        class Event:
            def __init__(self):
                self.index = next(events)

            def record(self):
                pass

            def elapsed_time(self, end):
                return end.index - self.index

        probe = ConvRotStepProbe(torch, self.dit, "cpu", 0, 0, lambda: 0,
                                 clock=lambda: next(readings), event=Event)
        probe.on_start(2)
        probe.on_step(0, 2, self.x, None, None)
        probe.resume_step()
        probe.on_step(1, 2, self.x, None, None)
        self.assertEqual([row["wall_interval_ms"] for row in probe.receipt(True)["steps"]], [2, 3])
        self.assertEqual([row["cuda_stream_interval_ms"] for row in probe.receipt(True)["steps"]], [1, 1])
        self.assertTrue(all(row["cuda_stream_interval_ms"] is None for row in probe.receipt(False)["steps"]))

    def test_exception_removes_patch_and_receipt_marks_partial_step(self):
        with self.assertRaisesRegex(RuntimeError, "fixture cancelled"):
            with self.probe.install(CpuLinear):
                self.probe.on_start(2)
                self.layer(self.x)
                self.probe.on_step(0, 2, self.x, None, None)
                self.layer(self.x)
                raise RuntimeError("fixture cancelled")
        self.assertNotIn("_prepare_dequant_operand", vars(self.layer))
        self.assertEqual(self.probe.bytes, 0)
        receipt = self.probe.receipt(False)
        self.assertFalse(receipt["complete"])
        self.assertEqual(receipt["partial_step"]["counts"], {"cross_step_hits": 1})
        with tempfile.TemporaryDirectory() as directory:
            job = {"id": "job", "backend": "native-h3-image", "executionId": "attempt", "status": "cancelled"}
            capture = Capture(job, Path(directory))
            capture.child = {"convrot_operand_cache": receipt}
            capture.finish(job)
            result = json.loads((Path(directory) / "attempt.json").read_bytes())["attempt"]
        self.assertEqual(result["status"], "cancelled")
        self.assertIsNone(result["output"])
        self.assertEqual(result["convrot_operand_cache"], receipt)
