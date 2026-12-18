"""Bundle the built console and the public sample without copying local captures."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithAssets(build_py):
    def run(self):
        dist = Path("design/instrument-web-prototype/dist")
        if not (dist / "index.html").is_file():
            raise RuntimeError("Build the frontend first (see README.md).")
        super().run()
        assets = Path(self.build_lib) / "roomsync" / "bundled"
        self.copy_tree(str(dist), str(assets / "dist"))
        for directory in ("features", "features_rich", "features_rhythm", "timelines"):
            target = assets / directory
            self.mkpath(str(target))
            self.copy_file(str(Path(directory) / "beabadoobee_Estranged.json"), str(target))


setup(cmdclass={"build_py": BuildWithAssets})
