import json
import unittest

from agent_mcp import paint_resource, protocol_resource
from canvas_page_bridge import CanvasPageBridge
from project_store import StoreError


class CanvasPageBridgeTests(unittest.TestCase):
    def setUp(self):
        self.time = 0
        self.bridge = CanvasPageBridge(now=lambda: self.time, ttl=10, capacity=3)
        self.page = {"sessionId": "page_one", "projectId": "prj_one", "visible": True, "busy": False}

    def submit(self, op="op_one", **extra):
        payload = {**self.bridge.current("prj_one"), "opId": op, "tool": "canvas_generate_node", "args": {"nodeId": "g1", "wait": False}}
        return self.bridge.submit({**payload, **extra})

    def assert_code(self, code, callback):
        with self.assertRaises(StoreError) as caught:
            callback()
        self.assertEqual(caught.exception.code, code)

    def test_no_page_hidden_ambiguous_and_project_binding(self):
        self.assert_code("NO_VISIBLE_CANVAS", self.bridge.current)
        self.bridge.heartbeat({**self.page, "visible": False})
        self.assert_code("NO_VISIBLE_CANVAS", self.bridge.current)
        self.bridge.heartbeat(self.page)
        self.assertEqual(self.bridge.current()["projectId"], "prj_one")
        self.assert_code("NO_VISIBLE_CANVAS", lambda: self.bridge.current("prj_other"))
        self.bridge.heartbeat({**self.page, "sessionId": "page_two"})
        self.assert_code("AMBIGUOUS_CANVAS", self.bridge.current)
        self.assert_code("CANVAS_SESSION_CHANGED", lambda: self.bridge.heartbeat({**self.page, "projectId": "prj_other"}))
        self.bridge.release({"sessionId": "page_two"})
        self.assertEqual(self.bridge.current()["sessionId"], "page_one")

    def test_dedup_never_redelivers_dispatched_generate(self):
        self.bridge.heartbeat(self.page)
        self.assertEqual(self.submit()["status"], "queued")
        self.assertEqual(self.submit()["status"], "queued")
        self.assertIsNone(self.bridge.heartbeat({**self.page, "busy": True})["command"])
        dispatched = self.bridge.heartbeat(self.page)["command"]
        self.assertEqual(dispatched["opId"], "op_one")
        self.assertIsNone(self.bridge.heartbeat(self.page)["command"])
        self.assertEqual(self.submit()["status"], "dispatched")
        self.assert_code("CANVAS_OP_CONFLICT", lambda: self.submit(args={"nodeId": "another"}))
        self.time = 11
        self.assertEqual(self.bridge.get("op_one")["status"], "unknown")
        self.bridge.heartbeat(self.page)
        self.assertEqual(self.submit()["status"], "unknown")
        self.assertIsNone(self.bridge.heartbeat(self.page)["command"])
        result = {**dispatched, "result": {"ok": True, "node": {"queueJobId": "job_one"}}}
        self.assert_code("CANVAS_SESSION_CHANGED", lambda: self.bridge.complete({**result, "sessionId": "wrong"}))
        self.assertEqual(self.bridge.complete(result)["result"]["node"]["queueJobId"], "job_one")
        self.assertEqual(self.bridge.complete(result)["status"], "done")
        self.assert_code("CANVAS_OP_CONFLICT", lambda: self.bridge.complete({**result, "result": {"ok": False}}))

    def test_paint_save_uses_the_existing_page_command_protocol(self):
        self.assertIn("canvas://paint", protocol_resource()["resources"])
        tool = paint_resource()["tool"]
        args = {"nodeId": "drawing", "action": "save"}
        self.bridge.heartbeat(self.page)
        self.assertEqual(self.submit("save_paint", tool=tool, args=args)["status"], "queued")
        dispatched = self.bridge.heartbeat(self.page)["command"]
        self.assertEqual(dispatched["tool"], "canvas_paint")
        self.assertEqual(dispatched["args"], args)
        self.assertIsNone(self.bridge.heartbeat(self.page)["command"])
        result = {"ok": True, "nodeId": "drawing"}
        self.assertEqual(self.bridge.complete({**dispatched, "result": result})["result"], result)

    def test_only_paint_strokes_can_use_the_larger_paint_payload_limit(self):
        self.bridge.heartbeat(self.page)
        schema = paint_resource()["inputSchema"]
        points = [
            {"x": index / 7 + 0.1234567890123456, "y": index / 11 + 0.9876543210987654,
             "pressure": (index + 1) / 2051}
            for index in range(schema["properties"]["points"]["maxItems"])
        ]
        args = {"nodeId": "drawing", "action": "stroke", "points": points}
        self.assertGreater(len(json.dumps(args).encode("utf-8")), 32 * 1024)
        self.assertEqual(self.submit("long_stroke", tool="canvas_paint", args=args)["status"], "queued")
        self.assertEqual(self.bridge.heartbeat(self.page)["command"]["args"]["points"], points)
        self.assert_code("BAD_REQUEST", lambda: self.submit("oversize_stroke", tool="canvas_paint",
                         args={**args, "points": points * 3}))
        self.assert_code("BAD_REQUEST", lambda: self.submit("oversize_control", tool="canvas_paint",
                         args={**args, "action": "control"}))
        self.assert_code("BAD_REQUEST", lambda: self.submit("other_tool", tool="canvas_update_node", args=args))

    def test_expiry_epoch_bounds_and_tools(self):
        self.bridge.heartbeat(self.page)
        self.submit()
        self.time = 11
        self.assertEqual(self.bridge.get("op_one")["status"], "expired")
        self.bridge.heartbeat(self.page)
        self.assert_code("CANVAS_EPOCH_CHANGED", lambda: self.submit(epoch="old_instance"))
        self.assert_code("BAD_REQUEST", lambda: self.submit("bad_tool", tool="evaluate_javascript"))
        self.assert_code("BAD_REQUEST", lambda: self.submit("bad_wait", args={"nodeId": "g1", "wait": True}))
        self.assert_code("BAD_REQUEST", lambda: self.submit("too_big", args={"nodeId": "g1", "prompt": "x" * 33000}))
        self.submit("op_two")
        self.submit("op_three")
        self.assert_code("CANVAS_CAPACITY", lambda: self.submit("op_four"))
        self.assertEqual(self.submit()["status"], "expired", 'capacity must not destroy dedup history')

    def test_launcher_can_create_or_open_projects_but_cannot_generate(self):
        page = {**self.page, "projectId": "launcher"}
        self.bridge.heartbeat(page)
        active = self.bridge.current()
        self.assertEqual(active["projectId"], "launcher")
        request = {**active, "opId": "create_project", "tool": "canvas_create_project", "args": {"name": "Comparison"}}
        self.assertEqual(self.bridge.submit(request)["status"], "queued")
        command = self.bridge.heartbeat(page)["command"]
        self.assertEqual(command["tool"], "canvas_create_project")
        self.bridge.complete({**command, "result": {"ok": True, "project": {"id": "prj_new"}}})
        self.assertEqual(self.bridge.submit(request)["status"], "done")
        self.assert_code("BAD_REQUEST", lambda: self.bridge.submit({**active, "opId": "not_a_canvas",
                         "tool": "canvas_generate_node", "args": {"nodeId": "g1", "wait": False}}))
        self.assert_code("BAD_REQUEST", lambda: self.bridge.heartbeat({**page, "sessionId": "bad_page", "projectId": "other"}))

    def test_full_presentation_payload_fits_without_raising_unrelated_tool_limits(self):
        self.bridge.heartbeat(self.page)
        pages = [{"id": f"slide{i}", "startFrame": i * 30, "endFrame": (i + 1) * 30,
                  "title": "演" * 80, "bullets": ["讲" * 96] * 4, "layout": "side", "motion": "reveal"}
                 for i in range(48)]
        self.assertEqual(self.submit(tool="canvas_set_video_presentation", args={"nodeId": "edit", "pages": pages})["status"], "queued")
        self.assertEqual(self.submit("editor", tool="canvas_update_node", args={"nodeId": "edit", "settings": {
            "editDocument": {"presentation": pages}}})["status"], "queued")
        self.assert_code("BAD_REQUEST", lambda: self.submit("long_prompt", tool="canvas_update_node",
                         args={"nodeId": "edit", "prompt": "讲" * 12000}))

    def test_open_project_command_stays_bound_to_original_page(self):
        self.bridge.heartbeat(self.page)
        request = {**self.bridge.current(), "opId": "open_project", "tool": "canvas_open_project", "args": {"projectId": "prj_two"}}
        self.bridge.submit(request)
        command = self.bridge.heartbeat(self.page)["command"]
        self.assert_code("CANVAS_SESSION_CHANGED", lambda: self.bridge.complete({**command,
                         "projectId": "prj_two", "result": {"ok": True}}))
        self.assertEqual(self.bridge.complete({**command, "result": {"ok": True}})["status"], "done")

    def test_download_video_accepts_wait_without_opening_a_browser(self):
        self.bridge.heartbeat(self.page)
        queued = self.submit('download_now', tool='canvas_download_video', args={
            'url': 'https://www.bilibili.com/video/BV1xx', 'wait': False, 'x': 40, 'y': 80,
        })
        self.assertEqual(queued['status'], 'queued')
        command = self.bridge.heartbeat(self.page)['command']
        self.assertEqual(command['tool'], 'canvas_download_video')
        self.assertEqual(command['args']['wait'], False)
        self.assertNotIn('password', json.dumps(command))
        self.bridge.complete({**command, 'result': {
            'ok': True, 'nodeId': 'note_download', 'jobId': 'job_download', 'status': 'queued', 'message': '已排队，准备下载',
        }})
        waiting = self.submit('download_wait', tool='canvas_download_video', args={
            'nodeId': 'note_download', 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'wait': True,
        })
        self.assertEqual(waiting['status'], 'queued')
        follow = self.bridge.heartbeat(self.page)['command']
        self.assertTrue(follow['args']['wait'])
        done = self.bridge.complete({**follow, 'result': {
            'ok': True, 'nodeId': 'note_download', 'jobId': 'job_wait', 'status': 'done', 'videoNodeId': 'media_video', 'message': '下载完成',
        }})
        self.assertEqual(done['result']['videoNodeId'], 'media_video')
        self.assert_code('BAD_REQUEST', lambda: self.submit('generate_still_rejects_wait', args={'nodeId': 'g1', 'wait': True}))

    def test_reference_library_dispatches_without_claiming_remote_load(self):
        self.bridge.heartbeat(self.page)
        self.submit('gallery', tool='canvas_open_reference_library', args={'library': 'pose'})
        command = self.bridge.heartbeat(self.page)['command']
        self.assertEqual(command['tool'], 'canvas_open_reference_library')
        result = self.bridge.complete({**command, 'result': {'ok': True, 'opened': True, 'remoteContentVerified': False}})
        self.assertFalse(result['result']['remoteContentVerified'])

    def test_inspect_node_dispatches_and_returns_only_confirmed_ack(self):
        self.bridge.heartbeat(self.page)
        self.submit('extension', tool='canvas_create_extension', args={'digest': 'a' * 64, 'nodeDefinitionId': 'three-image'})
        command = self.bridge.heartbeat(self.page)['command']
        self.assertEqual(command['tool'], 'canvas_create_extension')
        self.bridge.complete({**command, 'result': {'ok': True, 'node': {'id': 'generator-test'}}})

    def test_inspection_confirmed_ack(self):
        self.bridge.heartbeat(self.page)
        result = self.submit('inspect', tool='canvas_inspect_node', args={'nodeId': 'g1', 'stage': 'three_quarter_portrait'})
        self.assertEqual(result['status'], 'queued')
        command = self.bridge.heartbeat(self.page)['command']
        self.assertEqual(command['tool'], 'canvas_inspect_node')
        self.assertEqual(self.bridge.get('inspect')['status'], 'dispatched')
        result = self.bridge.complete({**command, 'result': {'ok': True, 'opened': True, 'nodeCount': 10, 'linkCount': 12}})
        self.assertEqual(result['result']['nodeCount'], 10)
        self.assertIsNone(self.bridge.heartbeat(self.page)['command'])

    def test_native_wait_preserves_job_id(self):
        job_id = 'n3d_' + 'a' * 32
        args = {'nodeId': 'lod', 'jobId': job_id, 'timeoutMs': 1500}
        self.assertEqual(self.bridge._bounded_wait_args(args), args)
        self.assert_code('BAD_REQUEST', lambda: self.bridge._bounded_wait_args({**args, 'jobId': '../other'}))

    def test_wait_for_node_is_bounded_and_not_redelivered(self):
        self.bridge.heartbeat(self.page)
        queued = self.submit('wait_node', tool='canvas_wait_for_node', args={'nodeId': 'g1'})
        self.assertEqual(queued['status'], 'queued')
        command = self.bridge.heartbeat(self.page)['command']
        self.assertEqual(command['tool'], 'canvas_wait_for_node')
        self.assertEqual(command['args']['timeoutMs'], 20000)
        self.assertIsNone(self.bridge.heartbeat(self.page)['command'])
        self.assertEqual(self.submit('wait_node', tool='canvas_wait_for_node', args={'nodeId': 'g1'})['status'], 'dispatched')
        self.assert_code('BAD_REQUEST', lambda: self.submit('wait_long', tool='canvas_wait_for_node', args={'nodeId': 'g1', 'timeoutMs': 300000}))
        self.assert_code('BAD_REQUEST', lambda: self.submit('wait_bool', tool='canvas_wait_for_node', args={'nodeId': 'g1', 'timeoutMs': True}))
        self.assert_code('BAD_REQUEST', lambda: self.submit('generate_wait', tool='canvas_generate_node', args={'nodeId': 'g1', 'wait': True}))
        self.bridge.complete({**command, 'result': {'ok': True, 'pending': True, 'node': {'status': 'running'}}})
        self.assertEqual(self.bridge.get('wait_node')['status'], 'done')

    def test_cancel_node_is_whitelisted_and_launcher_cannot_use_it(self):
        self.bridge.heartbeat(self.page)
        self.submit('cancel_node', tool='canvas_cancel_node', args={'nodeId': 'g1'})
        command = self.bridge.heartbeat(self.page)['command']
        self.assertEqual(command['tool'], 'canvas_cancel_node')
        self.assertIsNone(self.bridge.heartbeat(self.page)['command'])
        page = {**self.page, 'sessionId': 'launcher_page', 'projectId': 'launcher'}
        self.bridge.heartbeat(page)
        active = self.bridge.current('launcher')
        self.assert_code('BAD_REQUEST', lambda: self.bridge.submit({**active, 'opId': 'launcher_cancel', 'tool': 'canvas_cancel_node', 'args': {'nodeId': 'g1'}}))
        self.assert_code('BAD_REQUEST', lambda: self.bridge.submit({**active, 'opId': 'launcher_wait', 'tool': 'canvas_wait_for_node', 'args': {'nodeId': 'g1'}}))


if __name__ == '__main__':
    unittest.main()
