import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Optional

from app.pipeline.ir import TemplateSpec


EXTENDSCRIPT_DIR = Path(__file__).resolve().parent.parent / "extendscript"


def find_indesign_executable(configured_path: str = "") -> Optional[Path]:
    if configured_path:
        p = Path(configured_path)
        if p.exists():
            return p

    system = platform.system()
    if system == "Windows":
        adobe_dir = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Adobe"
        if adobe_dir.exists():
            for d in sorted(adobe_dir.glob("Adobe InDesign*"), reverse=True):
                exe = d / "InDesign.exe"
                if exe.exists():
                    return exe
    elif system == "Darwin":
        apps = Path("/Applications")
        for d in sorted(apps.glob("Adobe InDesign*"), reverse=True):
            exe = d / f"{d.name}.app" / "Contents" / "MacOS" / "Adobe InDesign"
            if exe.exists():
                return exe
    return None


def _windows_indesign_do_script(script_path: Path, args: list[str], timeout_sec: int = 60, exe_path: Optional[Path] = None) -> tuple[bool, str]:
    arg_list = ", ".join(f'"{a}"' for a in args)
    exe_str = str(exe_path) if exe_path else ""
    ps_cmd = (
        "$ErrorActionPreference = 'Stop'; "
        "$progIds = @('InDesign.Application'); "
        "try { "
        "  $regIds = Get-ChildItem 'Registry::HKEY_CLASSES_ROOT' -ErrorAction SilentlyContinue | "
        "    Where-Object { $_.PSChildName -like 'InDesign.Application.*' } | "
        "    Sort-Object PSChildName -Descending | ForEach-Object { $_.PSChildName }; "
        "  if ($regIds) { $progIds += $regIds } "
        "} catch {}; "
        "$app = $null; "
        "foreach ($progId in ($progIds | Select-Object -Unique)) { "
        "  try { $app = [Runtime.InteropServices.Marshal]::GetActiveObject($progId); if ($null -ne $app) { break } } catch {} "
        "}; "
        "if ($null -eq $app) { "
        # First ask COM to activate InDesign. Some installations register an
        # out-of-process COM server that starts only through New-Object.
        "  foreach ($progId in ($progIds | Select-Object -Unique)) { "
        "    try { $app = New-Object -ComObject $progId; if ($null -ne $app) { break } } catch {} "
        "  } "
        "}; "
        "if ($null -eq $app) { "
        "  $running = Get-Process -Name 'InDesign' -ErrorAction SilentlyContinue; "
        "  if (-not $running) { "
        f"    if ('{exe_str}' -ne '' -and (Test-Path '{exe_str}')) {{ "
        f"      Start-Process -FilePath '{exe_str}' -WindowStyle Minimized; "
        "      for ($w = 0; $w -lt 30 -and $null -eq $app; $w++) { "
        "        Start-Sleep -Seconds 1; "
        "        foreach ($progId in ($progIds | Select-Object -Unique)) { "
        "          try { $app = [Runtime.InteropServices.Marshal]::GetActiveObject($progId); if ($null -ne $app) { break } } catch {} "
        "        } "
        "      }; "
        "      if ($null -eq $app) { "
        "        foreach ($progId in ($progIds | Select-Object -Unique)) { "
        "          try { $app = New-Object -ComObject $progId; if ($null -ne $app) { break } } catch {} "
        "        } "
        "      } "
        "    } "
        "  } "
        "}; "
        "if ($null -eq $app) { Write-Error 'CO_E_SERVER_EXEC_FAILURE'; exit 2 }; "
        f"$app.DoScript('{script_path}', 1246973031, @({arg_list}))"
    )
    try:
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, timeout=timeout_sec)
        if res.returncode == 0:
            return True, ""
        err = (res.stderr or res.stdout or "").strip()
        if "80070005" in err or "E_ACCESSDENIED" in err or "Access is denied" in err:
            return False, (
                "Windows denied Adobe InDesign COM activation (0x80070005). "
                "Run InDesign and this automation under the same Windows account and privilege level, then retry."
            )
        if res.returncode == 2 or "80080005" in err or "CO_E_SERVER_EXEC_FAILURE" in err:
            return False, "Adobe InDesign COM server did not respond (ensure InDesign is open and running at the same privilege level)."
        return False, "Adobe InDesign ExtendScript could not run on this host."
    except subprocess.TimeoutExpired:
        return False, "Adobe InDesign COM automation timed out."


def _read_script_error(out_path: Path) -> str:
    err = Path(str(out_path) + ".error.txt")
    if err.exists():
        try:
            return err.read_text(encoding="utf-8").strip()
        finally:
            err.unlink(missing_ok=True)
    return ""


def inspect_template_with_indesign(
    template_path: Path,
    configured_exe: str = "",
) -> Optional[TemplateSpec]:
    exe = find_indesign_executable(configured_exe)
    if exe is None:
        return None

    script_path = EXTENDSCRIPT_DIR / "inspect_template.jsx"
    if not script_path.exists():
        return None

    out_json = template_path.with_suffix(".spec.json")
    if platform.system() == "Windows":
        ok, _ = _windows_indesign_do_script(script_path.resolve(), [str(template_path.resolve()), str(out_json.resolve())], timeout_sec=180, exe_path=exe)
        if not ok:
            return None
    elif platform.system() == "Darwin":
        osa = f'tell application "{exe.parent.parent.parent.stem}" to do script file "{script_path}" language javascript with arguments {{"{template_path}", "{out_json}"}}'
        subprocess.run(["osascript", "-e", osa], check=False, timeout=90)

    if out_json.exists():
        try:
            data = json.loads(out_json.read_text(encoding="utf-8"))
            out_json.unlink(missing_ok=True)
            return TemplateSpec(**data)
        except Exception:
            return None
    return None


def reconstruct_indd_with_indesign(
    template_path: Path,
    payload_json_path: Path,
    output_indd_path: Path,
    output_idml_path: Path,
    output_pdf_path: Path,
    configured_exe: str = "",
) -> tuple[bool, str]:
    exe = find_indesign_executable(configured_exe)
    if exe is None:
        return False, "Adobe InDesign is not installed on this host; native .indd generation requires an InDesign host."

    script_path = EXTENDSCRIPT_DIR / "reconstruct.jsx"
    if not script_path.exists():
        return False, "ExtendScript reconstruct.jsx not found."

    if platform.system() == "Windows":
        ok, msg = _windows_indesign_do_script(
            script_path.resolve(),
            [
                str(template_path.resolve()),
                str(payload_json_path.resolve()),
                str(output_indd_path.resolve()),
                str(output_idml_path.resolve()),
                str(output_pdf_path.resolve()),
            ],
            timeout_sec=300,
            exe_path=exe,
        )
        if ok and output_indd_path.exists():
            return True, "Generated native .indd via Adobe InDesign ExtendScript."
        script_err = _read_script_error(output_indd_path)
        return False, (f"{msg} ExtendScript error: {script_err}" if script_err else (msg or "InDesign ran but produced no .indd (script did not execute)."))

    if platform.system() == "Darwin":
        osa = (
            f'tell application "{exe.parent.parent.parent.stem}" to do script file "{script_path}" '
            f'language javascript with arguments {{"{template_path}", "{payload_json_path}", "{output_indd_path}", "{output_idml_path}", "{output_pdf_path}"}}'
        )
        res = subprocess.run(["osascript", "-e", osa], capture_output=True, text=True, timeout=180)
        if res.returncode == 0 and output_indd_path.exists():
            return True, "Generated native .indd via Adobe InDesign ExtendScript."
        return False, f"InDesign ExtendScript execution failed: {res.stderr.strip()}"

    return False, "Adobe InDesign desktop automation is only supported on Windows and macOS."


def export_indd_to_idml(
    template_path: Path,
    out_idml_path: Path,
    configured_exe: str = "",
) -> tuple[bool, str]:
    """Export an .indd/.indt template to a clean .idml template copy without altering the template."""
    exe = find_indesign_executable(configured_exe)
    if exe is None:
        return False, "Adobe InDesign is not installed on this host."
    script_path = EXTENDSCRIPT_DIR / "export_template_idml.jsx"
    if not script_path.exists():
        return False, "export_template_idml.jsx not found."

    if platform.system() == "Windows":
        ok, msg = _windows_indesign_do_script(
            script_path.resolve(),
            [str(template_path.resolve()), str(out_idml_path.resolve())],
            timeout_sec=180,
            exe_path=exe,
        )
        if ok and out_idml_path.exists():
            return True, "Exported template copy to IDML."
        script_err = _read_script_error(out_idml_path)
        return False, (f"{msg} ExtendScript error: {script_err}" if script_err else (msg or "InDesign ran but produced no IDML (script did not execute)."))

    if platform.system() == "Darwin":
        osa = (
            f'tell application "{exe.parent.parent.parent.stem}" to do script file "{script_path}" '
            f'language javascript with arguments {{"{template_path}", "{out_idml_path}"}}'
        )
        res = subprocess.run(["osascript", "-e", osa], capture_output=True, text=True, timeout=90)
        if res.returncode == 0 and out_idml_path.exists():
            return True, "Exported template copy to IDML."
        return False, res.stderr.strip()

    return False, "Unsupported OS for InDesign automation."


def idml_to_indd_with_indesign(
    idml_path: Path,
    output_indd_path: Path,
    output_pdf_path: Path,
    configured_exe: str = "",
) -> tuple[bool, str]:
    """Open the generated template-preserving IDML in InDesign and save it as .indd (+ PDF). No relayout."""
    exe = find_indesign_executable(configured_exe)
    if exe is None:
        return False, "Adobe InDesign is not installed on this host; native .indd generation requires an InDesign host."
    script_path = EXTENDSCRIPT_DIR / "idml_to_indd.jsx"
    if not script_path.exists():
        return False, "ExtendScript idml_to_indd.jsx not found."

    if platform.system() == "Windows":
        ok, msg = _windows_indesign_do_script(
            script_path.resolve(),
            [str(idml_path.resolve()), str(output_indd_path.resolve()), str(output_pdf_path.resolve())],
            timeout_sec=300,
            exe_path=exe,
        )
        if ok and output_indd_path.exists():
            return True, "Saved .indd from the template-preserving IDML via Adobe InDesign."
        script_err = _read_script_error(output_indd_path)
        return False, (f"{msg} ExtendScript error: {script_err}" if script_err else (msg or "InDesign ran but produced no .indd."))

    if platform.system() == "Darwin":
        osa = (
            f'tell application "{exe.parent.parent.parent.stem}" to do script file "{script_path}" '
            f'language javascript with arguments {{"{idml_path}", "{output_indd_path}", "{output_pdf_path}"}}'
        )
        res = subprocess.run(["osascript", "-e", osa], capture_output=True, text=True, timeout=300)
        if res.returncode == 0 and output_indd_path.exists():
            return True, "Saved .indd from the template-preserving IDML via Adobe InDesign."
        return False, f"InDesign ExtendScript execution failed: {res.stderr.strip()}"
    return False, "Adobe InDesign desktop automation is only supported on Windows and macOS."
