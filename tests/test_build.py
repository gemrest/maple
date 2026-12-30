import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

class BuildTests(unittest.TestCase):
    def test_header_changes_rebuild_dependants(self):
        test_directory = pathlib.Path(__file__).resolve().parent
        repository = test_directory.parent

        with tempfile.TemporaryDirectory(prefix='maple-build-') as directory:
            workspace = pathlib.Path(directory)

            shutil.copytree(repository / 'maple', workspace / 'maple')
            shutil.copyfile(repository / 'build.ninja', workspace / 'build.ninja')
            subprocess.run(['ninja'], cwd=workspace, check=True, capture_output=True)

            build_directory = workspace / 'build'
            outputs = list(build_directory.glob('*.o')) + [build_directory / 'maple']
            modification_times_nanoseconds = {output: output.stat().st_mtime_ns for output in outputs}

            subprocess.run(['ninja'], cwd=workspace, check=True, capture_output=True)

            for output, previous in modification_times_nanoseconds.items():
                self.assertEqual(output.stat().st_mtime_ns, previous, output.name)

            os.utime(workspace / 'maple/content.hh', None)
            subprocess.run(['ninja'], cwd=workspace, check=True, capture_output=True)

            rebuilt = {output.name for output, previous in modification_times_nanoseconds.items()
                       if output.stat().st_mtime_ns != previous}

            self.assertEqual(rebuilt, {'content.o', 'gemini.o', 'maple.o', 'maple'})

if __name__ == '__main__':
    unittest.main()
