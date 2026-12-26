import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import nodes


class _FakeImageTensor:
    def __init__(self):
        self._array = np.zeros((2, 2, 3), dtype=np.float32)

    def detach(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self._array


class CommentNormalizationTests(unittest.TestCase):
    def test_removes_bom_nul_and_unsafe_control_characters(self):
        result = nodes._normalize_comment_bytes(
            "\ufeffhello\x00world\x01\tline\n日本語😀"
        )

        self.assertEqual(result, "helloworld\tline\n日本語😀".encode("utf-8"))

    def test_truncates_at_utf8_character_boundary(self):
        result = nodes._normalize_comment_bytes("あ" * 30000)

        self.assertLessEqual(len(result), nodes.MAX_JPEG_COMMENT_BYTES)
        result.decode("utf-8")


class FilenameOverrideTests(unittest.TestCase):
    def test_blank_filename_keeps_default_components(self):
        for value in (None, "", "  "):
            with self.subTest(value=value):
                stem = nodes._build_filename_stem("image", "model", "20261226", value)
                self.assertEqual(stem, "image_model_20261226")

    def test_filename_override_is_a_single_component(self):
        for value in ("第1話 Scene__01", "第1話 Scene__01.JPG", "第1話 Scene__01.jpeg"):
            with self.subTest(value=value):
                stem = nodes._build_filename_stem("image", "model", "20261226", value)
                self.assertEqual(stem, "第1話 Scene__01")
        stem = nodes._build_filename_stem("image", None, "", r"../folder\Scene01")
        self.assertEqual(Path(stem).name, stem)
        self.assertNotIn("/", stem)
        self.assertNotIn("\\", stem)

    def test_named_batch_keeps_directories_and_continues_counter(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "work", "checkpoint")
            target.mkdir(parents=True)
            existing = target / "Scene01_0001.jpg"
            existing.write_bytes(b"keep")
            tensor = _FakeImageTensor()
            with mock.patch.object(nodes, "_resolve_gm_command", return_value="gm"), mock.patch.object(
                nodes.subprocess, "run", return_value=subprocess.CompletedProcess(["gm"], 0)
            ):
                nodes.GMImageJpegSave().save_images(
                    [tensor, tensor], "work", "prefix/label", "yyyyMMdd", 80, "4:2:2", False,
                    output_dir=temp_dir, label="checkpoint", filename="Scene01",
                )
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertEqual(
                sorted(path.name for path in target.iterdir()),
                ["Scene01_0001.jpg", "Scene01_0002.jpg", "Scene01_0003.jpg"],
            )


class OutputDirectoryTests(unittest.TestCase):
    def test_direct_output_skips_subdirectories_and_pattern_label_check(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root, "第1話", "images")
            result = nodes._build_save_dir(
                "*" + str(target), "prefix/label/date", "image", None, "20261226"
            )
            self.assertEqual(Path(result), target)
            self.assertTrue(target.is_dir())
            self.assertEqual(list(target.iterdir()), [])

            nested = nodes._build_save_dir(
                str(target), "prefix/date", "image", None, "20261226"
            )
            self.assertEqual(Path(nested), target / "image" / "20261226")
            with self.assertRaisesRegex(RuntimeError, "label"):
                nodes._build_save_dir(str(target), "label", "image", None, "20261226")

    def test_invalid_direct_output_cannot_fall_back_to_default(self):
        for value in ("*", "*relative", "*D:relative", "**" + os.getcwd()):
            with self.subTest(value=value), mock.patch.object(nodes.os, "makedirs") as mkdir:
                with self.assertRaisesRegex(RuntimeError, "absolute path"):
                    nodes._build_save_dir(value, "none", "image", None, "20261226")
                mkdir.assert_not_called()

    def test_rejects_windows_drive_relative_paths(self):
        for output_dir in ("C:foo", "D:foo", "c:", "Z:folder\\image"):
            with self.subTest(output_dir=output_dir):
                with self.assertRaisesRegex(RuntimeError, "drive-relative"):
                    nodes._resolve_base_output_dir(output_dir)

    def test_resolves_normal_relative_path_below_comfy_output(self):
        base_dir = os.path.abspath(os.path.join("test-output", "comfy-output"))

        with mock.patch.object(
            nodes,
            "_get_comfy_output_directory",
            return_value=base_dir,
        ):
            result = nodes._resolve_base_output_dir(os.path.join("foo", "images"))

        self.assertEqual(
            result,
            os.path.normpath(os.path.join(base_dir, "foo", "images")),
        )

    @unittest.skipUnless(os.name == "nt", "Windows path behavior")
    def test_accepts_windows_drive_absolute_paths(self):
        for output_dir in (r"C:\foo", r"D:\foo"):
            with self.subTest(output_dir=output_dir):
                self.assertEqual(
                    nodes._resolve_base_output_dir(output_dir),
                    os.path.normpath(output_dir),
                )


class FilenameCounterTests(unittest.TestCase):
    def test_next_counter_recognizes_five_digit_existing_files(self):
        with tempfile.TemporaryDirectory() as save_dir:
            Path(save_dir, "image_9999.jpg").touch()
            Path(save_dir, "image_10000.jpg").touch()

            self.assertEqual(nodes._next_counter(save_dir, "image"), 10001)

    def test_atomic_reservation_retries_when_candidate_exists(self):
        with tempfile.TemporaryDirectory() as save_dir:
            first_path, first_counter, first_file = nodes._reserve_output_file(
                save_dir,
                "image",
                1,
            )
            first_file.write(b"first reservation")
            first_file.flush()
            second_path, second_counter, second_file = nodes._reserve_output_file(
                save_dir,
                "image",
                1,
            )
            first_file.close()
            second_file.close()

            self.assertEqual(first_counter, 1)
            self.assertEqual(second_counter, 2)
            self.assertNotEqual(first_path, second_path)
            self.assertEqual(Path(first_path).read_bytes(), b"first reservation")


class CommentFileTests(unittest.TestCase):
    def _save_with_mocked_gm(self, comment, run_side_effect=None):
        captured = {}
        self.captured = captured

        def fake_run(cmd, **kwargs):
            comment_arg = cmd[cmd.index("-comment") + 1]
            captured["path"] = comment_arg[1:]
            captured["bytes"] = Path(captured["path"]).read_bytes()
            if run_side_effect:
                raise run_side_effect
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with tempfile.TemporaryDirectory() as output_dir:
            with mock.patch.object(nodes, "_resolve_gm_command", return_value="gm"):
                with mock.patch.object(nodes.subprocess, "run", side_effect=fake_run):
                    nodes.GMImageJpegSave().save_images(
                        [_FakeImageTensor()],
                        "test",
                        "none",
                        "none",
                        80,
                        "4:2:2",
                        False,
                        output_dir=output_dir,
                        comment=comment,
                    )

        return captured

    def test_passes_long_utf8_comment_through_a_temp_file(self):
        comment = "日本語😀" + ("A" * 5000)

        captured = self._save_with_mocked_gm(comment)

        self.assertEqual(captured["bytes"], comment.encode("utf-8"))
        self.assertFalse(os.path.exists(captured["path"]))

    def test_does_not_create_temp_file_without_comment(self):
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with tempfile.TemporaryDirectory() as output_dir:
            with mock.patch.object(nodes, "_resolve_gm_command", return_value="gm"):
                with mock.patch.object(nodes, "_write_temp_comment_file") as writer:
                    with mock.patch.object(
                        nodes.subprocess,
                        "run",
                        side_effect=fake_run,
                    ):
                        nodes.GMImageJpegSave().save_images(
                            [_FakeImageTensor()],
                            "test",
                            "none",
                            "none",
                            80,
                            "4:2:2",
                            False,
                            output_dir=output_dir,
                            comment=None,
                        )

        writer.assert_not_called()
        self.assertNotIn("-comment", commands[0])

    def test_removes_temp_file_when_graphicsmagick_fails(self):
        with self.assertRaises(RuntimeError):
            self._save_with_mocked_gm(
                "prompt",
                run_side_effect=OSError("test failure"),
            )

        self.assertFalse(os.path.exists(self.captured["path"]))

    def test_removes_reserved_output_when_graphicsmagick_fails(self):
        with tempfile.TemporaryDirectory() as output_dir:
            with mock.patch.object(nodes, "_resolve_gm_command", return_value="gm"):
                with mock.patch.object(
                    nodes.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        ["gm"],
                        1,
                        b"",
                        b"test failure",
                    ),
                ):
                    with self.assertRaises(RuntimeError):
                        nodes.GMImageJpegSave().save_images(
                            [_FakeImageTensor()],
                            "test",
                            "none",
                            "none",
                            80,
                            "4:2:2",
                            False,
                            output_dir=output_dir,
                        )

            self.assertEqual(list(Path(output_dir).glob("*.jpg")), [])


if __name__ == "__main__":
    unittest.main()
