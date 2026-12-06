"""Live export frames and continuation after the worker is interrupted."""
import os
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from PIL import Image

from project_store import ProjectStore
from video_edit_ffmpeg import FFmpegError, Runner
from video_edit_jobs import VideoEditJobs
from video_edit_testmedia import _frame, make_video, read_indices
from video_frame_export import FrameExporter, atomic_json, cleanup_workdir, write_job_record, write_preview_jpeg
from video_rhythm_jobs import VideoRhythmJobs


class SimulatedInterrupt(BaseException):
    pass


class PreviewFrameTests(unittest.TestCase):
    def test_rejects_nonpositive_dimensions(self):
        for width, height in ((0, 2), (2, 0), (-2, 0), (-2, -2)):
            with self.subTest(width=width, height=height):
                with self.assertRaises(FFmpegError):
                    write_preview_jpeg(b'', width, height, None)
                with self.assertRaises(FFmpegError):
                    FrameExporter(None, None, width=width, height=height, fps=None,
                                  preset=None, crf=None, total=1, identity=None, progress=None)

    def test_jpeg_keeps_the_frame_luma_block(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "preview.jpg"
            write_preview_jpeg(_frame(1, 128, 72), 128, 72, path)
            with Image.open(path) as image:
                self.assertEqual(image.size, (128, 72))
                self.assertGreater(image.getpixel((2, 2))[0], 200)
            write_preview_jpeg(_frame(0, 128, 72), 128, 72, path)
            with Image.open(path) as image:
                self.assertLess(image.getpixel((2, 2))[0], 40)

    def test_locked_preview_is_skipped_and_the_export_keeps_the_previous_jpeg(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "preview.jpg"
            write_preview_jpeg(_frame(0, 128, 72), 128, 72, path)
            original = path.read_bytes()
            real_replace = Path.replace

            def locked(self, target):
                if self.name == "preview.jpg.tmp":
                    raise PermissionError("sharing violation")
                return real_replace(self, target)

            with mock.patch.object(Path, "replace", locked):
                write_preview_jpeg(_frame(1, 128, 72), 128, 72, path)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse((path.parent / "preview.jpg.tmp").exists())

    def test_changed_plan_discards_saved_chunks(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary)
            atomic_json(workdir / "checkpoint.json", {"identity": "old", "total": 48})
            (workdir / "chunk-00000.ts").write_bytes(b"partial")
            atomic_json(workdir / "chunk-00000.json", {"frames": 24})
            exporter = FrameExporter(Runner(), workdir, width=128, height=72, fps=__import__("fractions").Fraction(24, 1),
                                     preset="medium", crf=14, total=48, identity="new", progress=lambda *args: None)
            self.assertEqual(exporter.resume_from, 0)
            self.assertFalse((workdir / "chunk-00000.ts").exists())


class WorkdirCleanupTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / 'Long export root'
        self.root.mkdir()
        self.job = self.root / 'Long export job'
        self.job.mkdir()
        self.outside = self.base / 'outside'
        self.outside.mkdir()
        for directory in (self.job, self.outside):
            for name in ('job.json', 'output.mp4', 'partial.tmp'):
                (directory / name).write_text('fixture')

    def junction(self, link, target):
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/j', str(link), str(target)],
                       check=True, capture_output=True)
        self.assertTrue(link.is_junction())

    def symlink(self, link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except OSError as error:
            if getattr(error, 'winerror', None) != 1314:
                raise
            self.skipTest('Windows symlink creation privilege is unavailable')

    def test_outside_root_and_parent_traversal_are_rejected(self):
        for path in (self.outside, self.root, self.root / '..' / self.outside.name):
            with self.subTest(path=path):
                cleanup_workdir(path, 'cancelled', root=self.root)
                self.assertTrue((self.outside / 'job.json').exists())
                self.assertTrue((self.job / 'job.json').exists())

    def test_symlink_as_job_or_root_is_rejected_even_when_target_is_inside(self):
        link = self.root / 'linked job'
        self.symlink(link, self.job, directory=True)
        alias = self.base / 'linked root'
        self.symlink(alias, self.root, directory=True)
        cleanup_workdir(link, 'completed', root=self.root)
        cleanup_workdir(alias / self.job.name, 'cancelled', root=alias)
        self.assertTrue((self.job / 'partial.tmp').exists())
        self.assertTrue(link.is_symlink())

    def test_cleanup_refuses_paths_flagged_as_symlinks(self):
        for flagged in (self.job, self.root, self.base):
            with self.subTest(flagged=flagged), mock.patch.object(Path, 'is_symlink', lambda path: path == flagged):
                cleanup_workdir(self.job, 'cancelled', root=self.root)
                self.assertTrue((self.job / 'job.json').exists())

    def test_nested_symlinks_do_not_touch_targets_during_cleanup(self):
        file_link = self.job / 'linked file'
        self.symlink(file_link, self.outside / 'job.json')
        self.symlink(self.job / 'linked directory', self.outside, directory=True)
        cleanup_workdir(self.job, 'completed', root=self.root)
        self.assertTrue(file_link.is_symlink())
        self.assertFalse((self.job / 'partial.tmp').exists())
        cleanup_workdir(self.job, 'cancelled', root=self.root)
        self.assertFalse(self.job.exists())
        self.assertTrue((self.outside / 'job.json').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows junction semantics')
    def test_cleanup_via_junction_to_job_or_root_inside_boundary(self):
        alias = self.base / 'junction root'
        self.junction(alias, self.root)
        link = alias / 'junction job'
        self.junction(link, self.job)
        cleanup_workdir(link, 'completed', root=self.root)
        self.assertEqual({item.name for item in self.job.iterdir()}, {'job.json', 'output.mp4'})
        cleanup_workdir(link, 'cancelled', root=alias)
        self.assertFalse(self.job.exists())
        self.assertFalse(link.is_junction())
        self.assertTrue(self.root.is_dir())

    @unittest.skipUnless(os.name == 'nt', 'Windows junction semantics')
    def test_external_junction_is_rejected_at_entry_and_not_followed_inside_job(self):
        link = self.root / 'external junction'
        self.junction(link, self.outside)
        cleanup_workdir(link, 'completed', root=self.root)
        cleanup_workdir(link, 'cancelled', root=self.root)
        self.assertTrue(link.is_junction())
        self.assertTrue((self.outside / 'partial.tmp').exists())
        self.junction(self.job / 'nested junction', self.outside)
        cleanup_workdir(self.job, 'cancelled', root=self.root)
        self.assertFalse(self.job.exists())
        self.assertTrue((self.outside / 'job.json').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows 8.3 alias semantics')
    def test_cleanup_via_real_short_path_when_volume_supports_it(self):
        import ctypes
        from ctypes import wintypes

        get_short_path = ctypes.WinDLL('kernel32', use_last_error=True).GetShortPathNameW
        get_short_path.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        get_short_path.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        size = get_short_path(str(self.job), buffer, len(buffer))
        self.assertGreater(size, 0)
        if Path(buffer.value).name == self.job.name:
            self.skipTest('Temporary volume did not assign an 8.3 alias to the test directory')
        short_path = Path(buffer.value)
        self.assertTrue(short_path.samefile(self.job))
        cleanup_workdir(short_path, 'completed', root=self.root)
        self.assertEqual({item.name for item in self.job.iterdir()}, {'job.json', 'output.mp4'})
        cleanup_workdir(short_path, 'cancelled', root=self.root)
        self.assertFalse(self.job.exists())


class InterruptedExportTests(unittest.TestCase):
    def setUp(self):
        self.previous_hook = threading.excepthook
        def ignore_simulated(args):
            if args.exc_type is not SimulatedInterrupt:
                self.previous_hook(args)
        threading.excepthook = ignore_simulated
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.store = ProjectStore(root / "projects", "video-resume-test")
        self.project = self.store.create("续跑")["id"]
        media = root / "media"
        media.mkdir()
        source = make_video(media / "clip.mp4", frames=48, text=False)
        with source.open("rb") as stream:
            self.asset = self.store.put_asset(self.project, source.name, stream, "video/mp4")["asset"]["path"]
        self.root = root

    def tearDown(self):
        threading.excepthook = self.previous_hook
        self.store.close()
        self.temporary.cleanup()

    def test_edit_restart_keeps_frames_and_serves_preview(self):
        reference = VideoEditJobs(self.root / "reference-jobs", self.store)
        try:
            done = reference.wait(reference.submit(self._edit_payload("edit-reference"))["id"], 180)
            self.assertEqual(done["status"], "completed", done.get("error"))
            expected = read_indices(reference.output_file(done["id"]))
        finally:
            reference.close()
        self.assertEqual(expected, list(range(48)))

        crashed = threading.Event()
        original = FrameExporter._seal

        def seal(exporter):
            original(exporter)
            if not crashed.is_set():
                crashed.set()
                raise SimulatedInterrupt()

        jobs = VideoEditJobs(self.root / "edit-jobs", self.store)
        try:
            with mock.patch.object(FrameExporter, "_seal", seal):
                job = jobs.submit(self._edit_payload("edit-resume"))
                self.assertTrue(crashed.wait(60))
                jobs.worker.join(10)
            self.assertFalse(jobs.worker.is_alive())
            preview = jobs.preview_jpeg(job["id"])
            self.assertTrue(preview.startswith(b"\xff\xd8"))
            self.assertIsInstance(jobs.get(job["id"])["previewFrame"], int)
            self.assertEqual(jobs.get(job["id"])["status"], "running")
        finally:
            jobs.close()

        resumed = VideoEditJobs(self.root / "edit-jobs", self.store)
        try:
            done = resumed.wait(job["id"], 180)
            self.assertEqual(done["status"], "completed", done.get("error"))
            self.assertEqual(done["result"]["resumedFrames"], 24)
            self.assertEqual(read_indices(resumed.output_file(job["id"])), expected)
            with self.assertRaises(Exception) as error:
                resumed.preview_jpeg(job["id"])
            self.assertEqual(error.exception.status, 404)
        finally:
            resumed.close()
        restored = VideoEditJobs(self.root / "edit-jobs", self.store)
        try:
            project = self.store.get(self.project)
            saved = restored.commit(job["id"], {"projectId": self.project, "revision": project["revision"]})
            self.assertTrue(saved["asset"]["path"].startswith("assets/"))
        finally:
            restored.close()

    def test_interrupted_export_is_kept_ahead_of_newer_finished_jobs(self):
        root = self.root / "priority-jobs"
        finished = "ved_" + "ab" * 16
        running = "ved_" + "cd" * 16
        finished_dir = root / finished
        finished_dir.mkdir(parents=True)
        (finished_dir / "output.mp4").write_bytes(b"done")
        write_job_record(finished_dir, {
            "version": 1, "id": finished, "status": "completed", "projectId": self.project,
            "nodeId": "done", "createdAt": 9000, "submission": self._edit_payload("done"), "result": {"bytes": 4},
        })
        write_job_record(root / running, {
            "version": 1, "id": running, "status": "running", "projectId": self.project,
            "nodeId": "live", "createdAt": 1, "submission": self._edit_payload("live"), "result": None,
        })
        jobs = VideoEditJobs(root, self.store, max_jobs=1)
        try:
            self.assertEqual(set(jobs.jobs), {running})
        finally:
            jobs.close()

    def test_cancelled_edit_is_not_resumed(self):
        jobs = VideoEditJobs(self.root / "cancel-jobs", self.store)
        try:
            job = jobs.submit(self._edit_payload("edit-cancel"))
            jobs.cancel(job["id"], self.project)
            done = jobs.wait(job["id"], 60)
            self.assertEqual(done["status"], "cancelled")
        finally:
            jobs.close()
        restarted = VideoEditJobs(self.root / "cancel-jobs", self.store)
        try:
            self.assertEqual(restarted.jobs, {})
        finally:
            restarted.close()

    def test_rhythm_restart_continues_the_same_frames(self):
        payload = {"projectId": self.project, "nodeId": "speed-resume", "input": self.asset,
                   "operation": "speed", "settings": {"schemaVersion": 1, "speed": 0.5, "audio": "mute"}}
        reference = VideoRhythmJobs(self.root / "rhythm-reference", self.store)
        try:
            done = reference.wait(reference.submit(payload)["id"], 180)
            expected = read_indices(reference.output_file(done["id"]))
        finally:
            reference.close()
        self.assertEqual(expected, [index // 2 for index in range(96)])

        crashed = threading.Event()
        original = FrameExporter._seal

        def seal(exporter):
            original(exporter)
            if not crashed.is_set():
                crashed.set()
                raise SimulatedInterrupt()

        jobs = VideoRhythmJobs(self.root / "rhythm-jobs", self.store)
        try:
            with mock.patch.object(FrameExporter, "_seal", seal):
                job = jobs.submit({**payload, "nodeId": "speed-interrupted"})
                self.assertTrue(crashed.wait(60))
                jobs.worker.join(10)
        finally:
            jobs.close()
        resumed = VideoRhythmJobs(self.root / "rhythm-jobs", self.store)
        try:
            done = resumed.wait(job["id"], 180)
            self.assertEqual(done["status"], "completed", done.get("error"))
            self.assertEqual(done["result"]["resumedFrames"], 24)
            self.assertEqual(read_indices(resumed.output_file(job["id"])), expected)
        finally:
            resumed.close()

    def _edit_payload(self, node_id):
        return {"projectId": self.project, "nodeId": node_id, "inputs": {"v1": self.asset}, "document": {
            "schemaVersion": 1,
            "outputProfile": {"fps": {"num": 24, "den": 1}, "audio": "clips", "crf": 14},
            "clips": [{"id": "a", "inputSlot": "v1", "sourceInPts": 0, "sourceOutPts": 48, "timebase": {"num": 1, "den": 24}}],
        }}


if __name__ == "__main__":
    unittest.main()
