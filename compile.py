import os
import nicegui
import PyInstaller.__main__

nicegui_path = os.path.dirname(nicegui.__file__)
sep = ";" if os.name == "nt" else ":"

PyInstaller.__main__.run([
    "app.py",
    "--name=IDSM",
    "--windowed",
    "--onefile",
    "--noconfirm",
    f"--add-data={nicegui_path}{sep}nicegui",
])
