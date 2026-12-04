"""
DaVinci Resolve integration: connection, clip-property reads, timeline
creation and the proxy render loop (render_proxies + post-render verification).

Split out of resolve_proxy_transcode.py, which re-exports every name here.
Proxy-folder and proxy-verification helpers that belong to the engine
(_finalize_spec_proxy_dirs, _acceptable_proxy_stems, _proxy_problem) are
reached through ``_engine()`` at call time, so this module never imports the
engine at load time (no import cycle, and running the engine as __main__
doesn't load a second copy of it).
"""

import os
import sys
import re
import json
import time
import uuid
import shutil
import hashlib
import logging
from pathlib import Path
from collections import defaultdict
from datetime import datetime
from typing import Optional, List, Dict, Tuple

from detectors import add_resolve_evidence as _add_resolve_evidence
from output_profiles import (
    PROXY_OUTPUT_EXTENSIONS,
    OutputProfile,
    ProfileError,
    ProfileUnverifiable,
    apply_to_project as _apply_output_profile,
    MAPPED_AUDIO_CHANNEL_MODES,
    build_audio_mapping,
    default_profile,
    expected_proxy_stem,
    find_sidecar_lut,
    output_dimensions,
    resolve_for_project as _resolve_profile_for_project,
    static_resolution as _static_profile_resolution,
    video_quality_value,
    with_fixed_bitrate,
)
from proxy_verify import probe_proxy
from models import CAMERA_STRUCTURES, MediaClip, CardInfo, TimelineSpec, RenderResult

log = logging.getLogger("proxy-transcode")

_ENGINE = None


def _bind_engine(module) -> None:
    """Called by resolve_proxy_transcode once it has loaded (see _engine)."""
    global _ENGINE
    _ENGINE = module


def _engine():
    """The engine module, for the proxy-dir / proxy-check helpers it owns."""
    if _ENGINE is None:
        import resolve_proxy_transcode  # noqa: F401  (binds itself on import)
    return _ENGINE


def _finalize_spec_proxy_dirs(*args, **kwargs):
    return _engine()._finalize_spec_proxy_dirs(*args, **kwargs)


def _acceptable_proxy_stems(*args, **kwargs):
    return _engine()._acceptable_proxy_stems(*args, **kwargs)


def _proxy_problem(*args, **kwargs):
    return _engine()._proxy_problem(*args, **kwargs)


# ============================================================================
# RESOLVE CONNECTION
# ============================================================================

def setup_resolve_env():
    """Set up Python path for Resolve scripting API."""
    api_path = os.environ.get(
        "RESOLVE_SCRIPT_API",
        "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
    )
    modules = os.path.join(api_path, "Modules")
    if modules not in sys.path:
        sys.path.insert(0, modules)

    lib_path = os.environ.get(
        "RESOLVE_SCRIPT_LIB",
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
    )
    lib_dir = os.path.dirname(lib_path)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)


def connect_to_resolve():
    """Connect to running Resolve instance. Returns resolve object or None."""
    setup_resolve_env()
    try:
        import DaVinciResolveScript as dvr
    except ImportError:
        log.error(
            "Cannot import DaVinciResolveScript. "
            "Ensure Resolve is installed and PYTHONPATH is set."
        )
        return None

    resolve = dvr.scriptapp("Resolve")
    if resolve is None:
        log.error("Cannot connect to Resolve. Is it running?")
        return None

    log.info(f"Connected to DaVinci Resolve {resolve.GetVersionString()}")
    return resolve


def read_clip_properties(resolve, clips: List[MediaClip]) -> List[MediaClip]:
    """
    Import clips into a temp Resolve project to read their properties,
    then clean up. Returns clips with populated metadata.
    """
    pm = resolve.GetProjectManager()
    temp_name = f"_proxy_scan_{datetime.now().strftime('%H%M%S')}"
    # Creating the temp project closes whatever the user had open; remember
    # it so it can be reopened afterwards instead of leaving them in an empty
    # project.
    prev_name = _current_project_name(pm)

    project = pm.CreateProject(temp_name)
    if not project:
        log.error("Could not create temp project to scan clips")
        return clips

    # Whatever happens while importing / reading (M11), the temp project is
    # closed and deleted and the user's project reopened.
    imported = None
    pool = None
    try:
        pool = project.GetMediaPool()
        root = pool.GetRootFolder()
        pool.SetCurrentFolder(root)

        # Import all clips
        paths = [c.path for c in clips]
        imported = pool.ImportMedia(paths)

        if not imported:
            log.warning("No clips could be imported into Resolve")
            return clips
        _read_imported_props(imported, clips)
    finally:
        _close_temp_project(pm, project, pool, imported, temp_name, prev_name)
    return clips


def _close_temp_project(pm, project, pool, imported, temp_name: str,
                        prev_name: Optional[str]) -> None:
    """Delete the temp scan project and reopen the user's. Each step is
    independent and never raises."""
    if imported and pool is not None:
        try:
            pool.DeleteClips(imported)
        except Exception as e:
            log.debug(f"Could not delete temp clips: {e}")
    try:
        pm.CloseProject(project)
    except Exception as e:
        log.warning(f"Could not close temp project {temp_name}: {e}")
    try:
        pm.DeleteProject(temp_name)
    except Exception as e:
        log.warning(f"Could not delete temp project {temp_name}: {e}")
    _reopen_project(pm, prev_name, temp_name)


def _read_imported_props(imported, clips: List[MediaClip]) -> None:
    """Fill `clips` from the imported MediaPoolItems' clip properties."""
    # Read properties from each imported clip
    # Build a path → clip mapping for reliable matching (handles duplicate basenames)
    path_map = {c.path: c for c in clips}
    filename_map: Dict[str, List[MediaClip]] = defaultdict(list)
    for c in clips:
        filename_map[c.filename].append(c)

    for mp_item in imported:
        props = mp_item.GetClipProperty()
        if not props:
            continue

        # Match by full file path first (handles duplicate basenames across offloads)
        file_path = str(props.get("File Path", ""))
        clip = path_map.get(file_path)
        if not clip:
            # Fall back to filename matching for compatibility
            item_name = mp_item.GetName()
            candidates = filename_map.get(item_name, [])
            if len(candidates) == 1:
                clip = candidates[0]
            elif not candidates:
                # Try stem matching as last resort
                for key, group in filename_map.items():
                    if Path(key).stem == Path(item_name).stem and len(group) == 1:
                        clip = group[0]
                        break
        if not clip:
            continue
        clip.resolve_props_read = True

        # Parse resolution
        res = props.get("Resolution", "")
        if "x" in str(res):
            parts = str(res).split("x")
            try:
                clip.width = int(parts[0].strip())
                clip.height = int(parts[1].strip())
            except (ValueError, IndexError):
                pass

        # Parse frame rate
        fps_str = str(props.get("FPS", props.get("Video FPS", "")))
        fps_str = re.sub(r'[^0-9.]', '', fps_str)
        try:
            if fps_str:
                clip.fps = float(fps_str)
        except ValueError:
            pass

        # Parse audio channels (keep the scan-time probe value if Resolve
        # reports none)
        try:
            ch = props.get("Audio Ch", props.get("Audio Channels", ""))
            if ch not in (None, ""):
                clip.audio_channels = int(str(ch).strip())
        except (ValueError, TypeError):
            pass

        # Parse duration
        try:
            dur = props.get("Duration", "")
            # Duration might be in frames or timecode — try frames first
            frames = props.get("Frames", "")
            if frames and clip.fps:
                clip.duration_sec = int(str(frames)) / clip.fps
            elif dur:
                # Try parsing as seconds
                clip.duration_sec = float(str(dur))
        except (ValueError, TypeError):
            pass

        # Codec (keep the scan-time probe value if Resolve reports none)
        codec = str(props.get("Video Codec", props.get("Codec", "")) or "").strip()
        if codec:
            clip.codec = codec

        # Camera model from Resolve metadata — add as evidence to detection result.
        # Use ONLY "Camera Type" (full model like "Canon EOS C400"). Do NOT fall
        # back to "Camera #": it is a unit designation (often just the letter
        # "A"/"B"), not a model, and would mislabel cards as A/B/C and route
        # media into Videos/A/ (finding #16, engine half).
        camera = props.get("Camera Type", "")
        if camera:
            camera_str = str(camera).strip()
            if clip.detection:
                # Add Resolve evidence to the detection result
                improved = _add_resolve_evidence(camera_str, clip.detection)
                if improved:
                    clip.camera_type = clip.detection.camera_label
            elif clip.camera_type in CAMERA_STRUCTURES:
                # Legacy fallback for clips without detection result
                clip.camera_type = camera_str


def _current_project_name(pm) -> Optional[str]:
    """Name of Resolve's open project, or None."""
    try:
        current = pm.GetCurrentProject()
        name = current.GetName() if current else None
    except Exception as e:
        log.debug(f"Could not read the open Resolve project: {e}")
        return None
    return str(name) if name else None


def _reopen_project(pm, prev_name: Optional[str], temp_name: str) -> None:
    """Reopen the project the user had open before a temp project replaced
    it. Never raises: failing to reopen only leaves Resolve on its default."""
    if not prev_name or prev_name == temp_name:
        return
    try:
        if not pm.LoadProject(prev_name):
            log.warning(f"Could not reopen Resolve project '{prev_name}'")
    except Exception as e:
        log.warning(f"Could not reopen Resolve project '{prev_name}': {e}")


# Project used by project_mode="reuse": one tidy project in Resolve's list
# instead of a new Proxy_<timestamp> project per render.
REUSE_PROJECT_NAME = "Proxy Transcoder"


PROJECT_MODES = ("new", "reuse")


# Staging folder (inside a proxy dir) for profiles that rename proxies.
STAGING_PREFIX = ".ptx_staging_"


_NTSC_BASES = (24, 30, 48, 60, 120)


def _format_resolve_fps(fps: float) -> str:
    """A frame rate as Resolve's timelineFrameRate setting spells it:
    24.0 -> "24", 23.976 -> "23.976", 29.97 -> "29.97", 59.94 -> "59.94".
    Returns "" when the rate is unknown."""
    try:
        fps = float(fps or 0)
    except (TypeError, ValueError):
        return ""
    if fps <= 0:
        return ""
    if abs(fps - round(fps)) < 0.005:
        return str(int(round(fps)))
    for base in _NTSC_BASES:
        ntsc = base * 1000 / 1001.0
        if abs(fps - ntsc) < 0.01:
            # 23.976, 29.97, 47.952, 59.94, 119.88
            return f"{ntsc:.3f}".rstrip("0").rstrip(".") if base in (24, 48) \
                else f"{ntsc:.2f}"
    return f"{fps:.3f}".rstrip("0").rstrip(".")


def _set_setting(obj, key: str, value: str) -> bool:
    """Set one project/timeline setting: obj.SetSettings({key: value}) (the
    Resolve 21 form) first, then obj.SetSetting(key, value). False if both
    are refused, missing or raise."""
    for name, args in (("SetSettings", ({key: value},)), ("SetSetting", (key, value))):
        setter = getattr(obj, name, None)
        if not callable(setter):
            continue
        try:
            if setter(*args):
                return True
        except Exception as e:
            log.debug(f"{name}({key!r}, {value!r}) raised {e}")
    return False


# How far Resolve's timeline frame rate may sit from the clips' before a job
# is refused. Tight enough that 24 never passes for 23.976 (0.024 apart);
# loose enough for 23.976 vs 24000/1001 rounding.
_TIMELINE_FPS_TOLERANCE = 0.01


def _read_timeline_fps(timeline) -> Optional[float]:
    """timeline.GetSetting("timelineFrameRate") as a number ("29.97 DF" ->
    29.97), or None when unavailable / empty / not numeric."""
    getter = getattr(timeline, "GetSetting", None)
    if not callable(getter):
        return None
    try:
        raw = getter("timelineFrameRate")
    except Exception as e:
        log.debug(f"GetSetting('timelineFrameRate') raised {e}")
        return None
    m = re.match(r'\s*(\d+(?:\.\d+)?)', str(raw or ""))
    if not m:
        return None
    value = float(m.group(1))
    return value if value > 0 else None


def _apply_timeline_settings(timeline, width: int, height: int, fps_str: str) -> bool:
    """Custom settings + size + frame rate on a timeline. Returns whether the
    frame rate was accepted (True when there was none to set)."""
    _set_setting(timeline, "useCustomSettings", "1")
    if width and height:
        _set_setting(timeline, "timelineResolutionWidth", str(width))
        _set_setting(timeline, "timelineResolutionHeight", str(height))
    if not fps_str:
        return True
    return _set_setting(timeline, "timelineFrameRate", fps_str)


def _create_source_timeline(pool, project, name: str, items, width: int,
                            height: int, fps_str: str):
    """Make the job's timeline: (timeline, name_used, fps_accepted, error).

    Preferred: CreateEmptyTimeline, set size and frame rate while it is still
    EMPTY (Resolve can lock a timeline's rate once it holds clips), make it
    current, then AppendToTimeline. Falls back to CreateTimelineFromClips +
    settings when this Resolve lacks the empty-timeline calls or won't make
    one. A name already taken is retried once with a time suffix."""
    names = [name, f"{name}_{datetime.now().strftime('%H%M%S')}"]
    create_empty = getattr(pool, "CreateEmptyTimeline", None)
    append = getattr(pool, "AppendToTimeline", None)
    if callable(create_empty) and callable(append):
        for tl_name in names:
            try:
                timeline = create_empty(tl_name)
            except Exception as e:
                log.debug(f"CreateEmptyTimeline({tl_name!r}) raised {e}")
                timeline = None
            if not timeline:
                continue
            fps_ok = _apply_timeline_settings(timeline, width, height, fps_str)
            project.SetCurrentTimeline(timeline)
            try:
                appended = append(items)
            except Exception as e:
                log.warning(f"  AppendToTimeline failed for '{tl_name}': {e}")
                appended = None
            if not appended:
                deleter = getattr(pool, "DeleteTimelines", None)
                if callable(deleter):
                    try:
                        deleter([timeline])
                    except Exception:
                        pass
                return None, tl_name, fps_ok, f"Failed to add the clips to timeline '{tl_name}'"
            return timeline, tl_name, fps_ok, None
    for tl_name in names:
        timeline = pool.CreateTimelineFromClips(tl_name, items)
        if timeline:
            fps_ok = _apply_timeline_settings(timeline, width, height, fps_str)
            return timeline, tl_name, fps_ok, None
    return None, name, False, f"Failed to create timeline '{name}'"


def _select_premiere_preset(presets) -> Optional[str]:
    """The Premiere XML render preset: exact "Premiere XML", then any name
    containing "premiere xml" (any case), then any containing "premiere"."""
    names = [str(p) for p in (presets or [])]
    if "Premiere XML" in names:
        return "Premiere XML"
    for needle in ("premiere xml", "premiere"):
        for name in names:
            if needle in name.casefold():
                return name
    return None


def _drop_empty_staging(result) -> None:
    """A job that never got queued leaves its staging folder empty: remove
    it now (only if empty) so no `.ptx_staging_*` folder is left behind."""
    staging = getattr(result, "_staging_dir", None)
    if not staging:
        return
    try:
        os.rmdir(staging)
    except OSError:
        pass


def _staging_dir_name(timeline_name: str, spec_index: Optional[int] = None,
                      card_folder: str = "") -> str:
    """Staging folder name for one render job. With `spec_index` it is unique
    per job (H4): two specs with the same timeline name (two cards with the
    same reel id) sharing a proxy dir never share, or clean, one staging
    folder. The hash covers the card folder and timeline name."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", timeline_name or "job").strip("._") or "job"
    if spec_index is None:
        return f"{STAGING_PREFIX}{safe[:80]}"
    digest = hashlib.sha1(
        f"{card_folder}\0{timeline_name}".encode("utf-8", "surrogatepass")
    ).hexdigest()[:8]
    return f"{STAGING_PREFIX}{safe[:64]}_{spec_index}_{digest}"


def _clear_staging(staging: Path) -> None:
    """Empty a job's staging folder of leftovers from a render that never
    finished (those files were never verified, so they're not proxies)."""
    try:
        entries = list(staging.iterdir())
    except OSError:
        return
    for f in entries:
        try:
            if f.is_file() and (f.suffix.lower() in PROXY_OUTPUT_EXTENSIONS
                                or f.suffix.lower() == ".xml"):
                f.unlink()
        except OSError as e:
            log.warning(f"Could not clear stale staging file {f}: {e}")


def _item_name(item) -> str:
    try:
        return str(item.GetName())
    except Exception:
        return "clip"


def _embedded_audio_channels(item, fallback: int) -> int:
    """embedded_audio_channels from MediaPoolItem.GetAudioMapping() (a JSON
    string), else `fallback` (the timeline spec's channel count)."""
    getter = getattr(item, "GetAudioMapping", None)
    if getter is not None:
        try:
            raw = getter()
            data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if isinstance(data, dict):
                n = int(data.get("embedded_audio_channels") or 0)
                if n > 0:
                    return n
        except Exception as e:
            log.debug(f"GetAudioMapping failed for {_item_name(item)}: {e}")
    return int(fallback or 0)


def _apply_audio_mapping(items, mode: str, fallback_channels: int) -> List[str]:
    """Set each imported clip's audio mapping for the profile's channel mode,
    BEFORE its timeline is made (the timeline's tracks follow the mapping).
    Only for mono_tracks / ch1_2_mono / stereo; same_as_source leaves
    Resolve's mapping alone. Returns warnings; never raises."""
    if mode not in MAPPED_AUDIO_CHANNEL_MODES:
        return []
    unsupported = 0
    refused: List[str] = []
    for item in items or []:
        setter = getattr(item, "SetAudioMapping", None)
        if setter is None:
            unsupported += 1
            continue
        mapping = build_audio_mapping(mode, _embedded_audio_channels(item, fallback_channels))
        if mapping is None:
            continue   # no audio on this clip
        try:
            ok = bool(setter(json.dumps(mapping)))
        except Exception as e:
            log.warning(f"  SetAudioMapping failed for {_item_name(item)}: {e}")
            ok = False
        if not ok:
            refused.append(_item_name(item))
    label = {"mono_tracks": "mono tracks", "ch1_2_mono": "ch 1-2 mono tracks"}.get(
        mode, "stereo")
    warnings = []
    if unsupported:
        warnings.append(f"This Resolve can't set clip audio mapping from a script, so "
                        f"{unsupported} clip(s) kept their source audio layout instead "
                        f"of {label}.")
    if refused:
        more = f" (and {len(refused) - 3} more)" if len(refused) > 3 else ""
        warnings.append(f"Resolve refused the {label} audio mapping for "
                        f"{', '.join(refused[:3])}{more}; those kept their source layout.")
    return warnings


def _timeline_item_path(item) -> Optional[str]:
    """Source file path of a timeline item (its media pool clip's
    'File Path'), or None."""
    try:
        mpi = item.GetMediaPoolItem()
        path = mpi.GetClipProperty("File Path") if mpi else None
    except Exception:
        return None
    if isinstance(path, dict):   # some Resolve builds return {prop: value}
        path = path.get("File Path")
    return str(path) if path else None


def _set_item_lut(item, lut_path: str) -> bool:
    """LUT on node 1 of a timeline item's grade. Resolve 21's canonical call
    is Graph.SetLUT(nodeIndex, lutPath) via TimelineItem.GetNodeGraph();
    TimelineItem.SetLUT(nodeIndex, lutPath) is the deprecated form, tried as
    a fallback for older Resolves. lut_path is relative to Resolve's LUT
    folder (Resolve refuses files it hasn't discovered there). Never raises."""
    getter = getattr(item, "GetNodeGraph", None)
    if callable(getter):
        try:
            graph = getter()
            if graph is not None and graph.SetLUT(1, lut_path):
                reader = getattr(graph, "GetLUT", None)
                if callable(reader):
                    try:
                        got = reader(1)
                        if not got:
                            log.debug(f"Graph.GetLUT(1) is empty after SetLUT for "
                                      f"{_item_name(item)}")
                    except Exception:
                        pass
                return True
        except Exception as e:
            log.debug(f"Graph.SetLUT failed for {_item_name(item)}: {e}")
    setter = getattr(item, "SetLUT", None)
    if callable(setter):
        try:
            return bool(setter(1, lut_path))
        except Exception as e:
            log.debug(f"TimelineItem.SetLUT failed for {_item_name(item)}: {e}")
    return False


def _names_text(names: List[str]) -> str:
    more = f" (and {len(names) - 3} more)" if len(names) > 3 else ""
    return f"{', '.join(names[:3])}{more}"


# ---------------------------------------------------------------------------
# LUT staging. Resolve's SetLUT only takes LUTs it has discovered in its LUT
# folder (after RefreshLUTList), referenced by their path relative to that
# folder; a .cube on a camera drive or anywhere else is refused. So every
# LUT outside the folder is COPIED into <lut root>/_ProxyTranscoder/<run id>/
# for the run, and the run's folder is removed once rendering has finished.
# ---------------------------------------------------------------------------

LUT_STAGING_DIRNAME = "_ProxyTranscoder"
LUT_STAGING_STALE_SEC = 7 * 24 * 3600   # other runs' folders older than this are swept
_MAC_RESOLVE_LUT_ROOT = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT"


def _resolve_lut_root() -> Path:
    """Resolve's master LUT folder. PROXY_TRANSCODER_LUT_DIR overrides it
    (hermetic tests, unusual installs)."""
    env = os.environ.get("PROXY_TRANSCODER_LUT_DIR")
    if env:
        return Path(env).expanduser()
    if sys.platform.startswith("win"):
        base = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
        return Path(base) / "Blackmagic Design" / "DaVinci Resolve" / "Support" / "LUT"
    if sys.platform.startswith("linux"):
        return Path("/opt/resolve/LUT")
    return Path(_MAC_RESOLVE_LUT_ROOT)


def _rel_inside(path: Path, root: Path) -> Optional[str]:
    """path relative to root (posix separators) when it is strictly inside
    it, else None. Both resolved, so symlinked roots still match."""
    try:
        rel = Path(os.path.realpath(path)).relative_to(Path(os.path.realpath(root)))
    except (ValueError, OSError):
        return None
    text = rel.as_posix()
    return text if text not in ("", ".") else None


class LutStager:
    """Maps a profile's LUT files to the relative paths Resolve's SetLUT
    takes, copying external ones into the LUT folder for one run.

    The caller owns cleanup(): call it only after Resolve has rendered (it
    reads the LUT at render time, not at SetLUT)."""

    def __init__(self, run_id: Optional[str] = None, root: Optional[Path] = None):
        self.root = Path(root) if root is not None else _resolve_lut_root()
        self.run_id = run_id or (f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_"
                                 f"{os.getpid()}_{uuid.uuid4().hex[:6]}")
        self._refs: Dict[str, str] = {}      # abs source path -> relative ref
        self.staged_count = 0
        self.dirty = False                   # staged since the last refresh
        self.refreshed = False
        self._swept = False
        self.any_queued = False              # set by _render_proxies
        self.project = None                  # the render project, once open

    @property
    def run_dir(self) -> Path:
        return self.root / LUT_STAGING_DIRNAME / self.run_id

    def resolve(self, lut_path: str) -> Tuple[Optional[str], Optional[str]]:
        """(relative ref for SetLUT, None) or (None, warning text)."""
        text = str(lut_path or "").strip()
        if not text:
            return None, "no LUT file was chosen"
        p = Path(text).expanduser()
        if not p.is_absolute():
            candidate = self.root / p
            rel = _rel_inside(candidate, self.root)
            if rel is not None and candidate.is_file():
                return rel, None     # already one of Resolve's LUTs
            # A relative path only ever means "inside Resolve's LUT folder",
            # never the bridge's working directory.
            return None, f"the LUT {text} wasn't found in Resolve's LUT folder ({self.root})"
        if not p.is_file():
            return None, f"the LUT {text} wasn't found"
        rel = _rel_inside(p, self.root)
        if rel is not None:
            return rel, None
        return self._stage(p)

    def _stage(self, src: Path) -> Tuple[Optional[str], Optional[str]]:
        key = os.path.abspath(str(src))
        if key in self._refs:
            return self._refs[key], None
        digest = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:10]
        name = f"{digest}_{src.name}"
        dest = self.run_dir / name
        self._sweep_stale()
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            # copyfile, not copy2: a LUT off an archived card can carry the
            # Finder "Locked" (UF_IMMUTABLE) flag, which would make the staged
            # copy undeletable by cleanup().
            shutil.copyfile(str(src), str(dest))
        except OSError as e:
            msg = (f"couldn't copy the LUT {src.name} into Resolve's LUT folder "
                   f"({self.root}): {e.strerror or e}. Make that folder writable "
                   "for your user (or copy the LUT there yourself)")
            log.warning(msg)
            return None, msg
        rel = f"{LUT_STAGING_DIRNAME}/{self.run_id}/{name}"
        self._refs[key] = rel
        self.staged_count += 1
        self.dirty = True
        return rel, None

    def _sweep_stale(self) -> None:
        """Best effort, once per run: remove other runs' staging folders
        older than LUT_STAGING_STALE_SEC (left by a crash or a queue-only
        run). Never raises."""
        if self._swept:
            return
        self._swept = True
        base = self.root / LUT_STAGING_DIRNAME
        cutoff = time.time() - LUT_STAGING_STALE_SEC
        try:
            entries = list(os.scandir(base))
        except OSError:
            return
        for e in entries:
            try:
                if e.name == self.run_id or not e.is_dir(follow_symlinks=False):
                    continue
                if e.stat(follow_symlinks=False).st_mtime < cutoff:
                    shutil.rmtree(e.path, ignore_errors=True)
            except OSError:
                continue

    def refresh(self, project) -> None:
        """project.RefreshLUTList() once for everything staged so far. Stays
        dirty (retried next time) when the refresh fails."""
        if self.refreshed and not self.dirty:
            return
        refresher = getattr(project, "RefreshLUTList", None)
        if callable(refresher):
            try:
                refresher()
            except Exception as e:
                log.debug(f"RefreshLUTList failed: {e}")
                return
        self.refreshed, self.dirty = True, False

    def cleanup(self) -> None:
        """Remove this run's staged LUTs, and the _ProxyTranscoder folder
        when nothing else is left in it. Never raises."""
        try:
            if self.run_dir.exists():
                shutil.rmtree(self.run_dir, ignore_errors=True)
            parent = self.run_dir.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError as e:
            log.debug(f"LUT staging cleanup failed: {e}")


def _apply_luts(project, timeline, profile: OutputProfile,
                stager: Optional[LutStager] = None) -> List[str]:
    """Put the profile's viewing LUT on every clip of the timeline's first
    video track: the per-clip camera .cube beside each source (sidecar) or
    one user-chosen file (custom). Every LUT is first made visible to
    Resolve (already in its LUT folder, or staged into it), then the LUT list
    is refreshed ONCE and SetLUT gets the folder-relative path. Returns
    warnings; never raises, and a LUT problem never stops the job (the proxy
    renders without that LUT). The stager's cleanup is the caller's job."""
    if not profile.applies_lut:
        return []
    if stager is None:
        stager = LutStager()
    warnings: List[str] = []
    custom_ref = None
    if profile.lut_mode == "custom":
        custom_ref, problem = stager.resolve(profile.lut_path)
        if custom_ref is None:
            if "wasn't found" in (problem or "") or not profile.lut_path:
                return [f"The custom LUT {profile.lut_path or '(none)'} wasn't found, so "
                        "these proxies were rendered without a LUT."]
            return [f"The custom LUT wasn't applied: {problem}. These proxies were "
                    "rendered without a LUT."]
    try:
        items = list(timeline.GetItemListInTrack("video", 1) or [])
    except Exception as e:
        return [f"Couldn't read the timeline's clips to apply the LUT ({e}); "
                "rendered without a LUT."]
    no_sidecar: List[str] = []
    not_staged: List[str] = []
    planned = []      # (item, ref, display name of the source LUT)
    for item in items:
        if custom_ref is not None:
            planned.append((item, custom_ref, os.path.basename(profile.lut_path)))
            continue
        src = _timeline_item_path(item)
        found = find_sidecar_lut(src) if src else None
        if found is None:
            no_sidecar.append(Path(src).name if src else _item_name(item))
            continue
        ref, _problem = stager.resolve(str(found))
        if ref is None:
            not_staged.append(f"{_item_name(item)} ({found.name})")
            continue
        planned.append((item, ref, found.name))
    if planned:
        stager.refresh(project)   # once, after everything is staged
    refused: List[str] = []
    for item, ref, shown in planned:
        if not _set_item_lut(item, ref):
            refused.append(f"{_item_name(item)} ({shown})")
    if no_sidecar:
        warnings.append(f"No sidecar .cube LUT beside {_names_text(no_sidecar)}; "
                        "rendered without a LUT.")
    if not_staged:
        warnings.append(f"Couldn't copy the LUT for {_names_text(not_staged)} into "
                        f"Resolve's LUT folder ({stager.root}); make it writable. "
                        "Rendered without a LUT.")
    if refused:
        warnings.append(f"Resolve refused the LUT for {_names_text(refused)}; "
                        "rendered without it.")
    return warnings


def _aspect_differs(a_w: int, a_h: int, b_w: int, b_h: int) -> bool:
    if not (a_w and a_h and b_w and b_h):
        return True    # unknown: assume it does, so bars beat a stretch
    return abs(a_w / a_h - b_w / b_h) > 0.005


def _apply_pad_scaling(timeline, out_w: int, out_h: int,
                       src_w: int = 0, src_h: int = 0) -> List[str]:
    """scale_mode 'pad' (call only for a profile that pads_to_box): the
    proxy is exactly out_w x out_h with the whole picture fit inside it
    (letterbox/pillarbox, no crop, no stretch). The TIMELINE gets its own
    output resolution (not matching the timeline resolution) and Resolve's
    "Scale entire image to fit" for both input and output mismatches. Only
    the timeline is changed, never the project (a reused project's other
    timelines keep their scaling). Nothing when the box has the source's
    aspect. Returns warnings; never raises."""
    if not (out_w and out_h):
        return []
    if src_w and src_h and not _aspect_differs(src_w, src_h, out_w, out_h):
        return []
    refused = []
    for key, value in (("timelineOutputResMatchTimelineRes", "0"),
                       ("timelineOutputResolutionWidth", str(out_w)),
                       ("timelineOutputResolutionHeight", str(out_h)),
                       ("timelineInputResMismatchBehavior", "scaleToFit"),
                       ("timelineOutputResMismatchBehavior", "scaleToFit")):
        if not _set_setting(timeline, key, value):
            refused.append(key)
    if not refused:
        return []
    return [f"Resolve didn't take 'scale entire image to fit' for the {out_w}x{out_h} "
            f"padded frame ({', '.join(refused)}); check the proxies for cropping "
            "or stretching."]


def _open_render_project(pm, project_mode: str):
    """(project, name, created_now) for render_proxies; project None on failure.

    new: a fresh Proxy_<timestamp> project. reuse: the "Proxy Transcoder"
    project (already open, loaded, or created if it doesn't exist yet)."""
    if project_mode == "reuse":
        name = REUSE_PROJECT_NAME
        if _current_project_name(pm) == name:
            return pm.GetCurrentProject(), name, False
        loader = getattr(pm, "LoadProject", None)
        project = None
        if loader is not None:
            try:
                project = loader(name)
            except Exception as e:
                log.debug(f"LoadProject({name!r}) raised {e}")
        if project:
            return project, name, False
        project = pm.CreateProject(name)
        return project, name, bool(project)

    name = f"Proxy_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    project = pm.CreateProject(name)
    if not project:
        # Project name might already exist — try with a suffix
        name = f"{name}_{os.getpid()}"
        project = pm.CreateProject(name)
    return project, name, bool(project)


def render_proxies(resolve, specs: List[TimelineSpec], output_base: str,
                   bitrate: int = 0, auto_render: bool = False,
                   progress_callback=None,
                   output_mode: str = "sibling",
                   profile: Optional[OutputProfile] = None,
                   project_mode: str = "new",
                   force_rerender: bool = False,
                   cancel_check=None) -> List[RenderResult]:
    """Create the Resolve project, timelines and render jobs (see
    _render_proxies). LUTs the profile needs are staged into Resolve's LUT
    folder for this run and removed in `finally` once rendering is over
    (auto_render) or when nothing was queued. Queued-only jobs (no
    auto_render) still need them when the user renders later, so those staged
    LUTs are left in place, and so are they while Resolve is still rendering
    (an exception mid-render must not pull a LUT out from under it).

    cancel_check: optional callable; True just before StartRendering means
    the jobs stay queued-but-unrendered and nothing is started."""
    eff = profile or default_profile()
    lut_stager = LutStager() if eff.applies_lut else None
    try:
        return _render_proxies(resolve, specs, output_base, bitrate=bitrate,
                               auto_render=auto_render,
                               progress_callback=progress_callback,
                               output_mode=output_mode, profile=profile,
                               project_mode=project_mode,
                               force_rerender=force_rerender,
                               lut_stager=lut_stager,
                               cancel_check=cancel_check)
    finally:
        if lut_stager is not None:
            if _still_rendering(lut_stager.project):
                log.warning(f"Resolve is still rendering; staged LUTs left in "
                            f"{lut_stager.run_dir}.")
            elif auto_render or not lut_stager.any_queued or not lut_stager.staged_count:
                lut_stager.cleanup()
            else:
                log.info(f"Staged LUTs left in {lut_stager.run_dir} for the queued "
                         "render jobs; delete the folder after rendering.")


def _still_rendering(project) -> bool:
    """project.IsRenderingInProgress(), False when unknown. Never raises."""
    if project is None:
        return False
    try:
        return bool(project.IsRenderingInProgress())
    except Exception:
        return False


def _render_proxies(resolve, specs: List[TimelineSpec], output_base: str,
                    bitrate: int = 0, auto_render: bool = False,
                    progress_callback=None,
                    output_mode: str = "sibling",
                    profile: Optional[OutputProfile] = None,
                    project_mode: str = "new",
                    force_rerender: bool = False,
                    lut_stager: Optional[LutStager] = None,
                    cancel_check=None) -> List[RenderResult]:
    """
    Create Resolve project, timelines, and render jobs for proxy transcoding.

    Workflow matches Josh's Loom walkthrough:
    1. Create bin per card
    2. Import clips into bin
    3. Set the project frame rate/size, map clip audio (profile's channel
       mode), create timeline from clips (named same as card)
    4. Switch to Deliver, load Premiere XML preset
    5. Apply the output profile (format, codec, bitrate, size; default H.264
       at source res with the auto bitrate ladder), unique names off
    6. Set output to {CameraType}_Proxy folder
    7. Add to render queue

    The profile is checked against this Resolve's formats/codecs BEFORE any
    project is created; a profile Resolve can't render raises ProfileError and
    nothing happens. Per job, a format/codec Resolve doesn't take means that
    timeline is not queued (it would render something else).

    project_mode: "new" (default) makes a Proxy_<timestamp> project per run;
    "reuse" renders in one "Proxy Transcoder" project (loaded, or created the
    first time), clearing its old render jobs so only this run's jobs render.

    A profile with a file name prefix/suffix renders each job into a private
    staging folder inside the proxy dir; post-render verification (auto_render)
    moves each verified file to its final {prefix}{stem}{suffix}{ext} name.

    force_rerender (clips that already have a proxy are rendered again) also
    renders through staging: the old proxy stays untouched until the new file
    is verified and os.replace'd over it, so a failed or cancelled re-render
    never truncates a good proxy, and an old proxy can never pass
    verification for a clip that didn't render.

    Each timeline is created EMPTY, given the clips' size and frame rate, and
    only then filled (CreateTimelineFromClips is the fallback); a timeline
    Resolve still reports at another frame rate is not queued.
    """
    if project_mode not in PROJECT_MODES:
        raise ValueError(f"project_mode must be one of {', '.join(PROJECT_MODES)}")
    pm = resolve.GetProjectManager()
    profile = with_fixed_bitrate(profile or default_profile(), bitrate)
    if (profile.renames_output or force_rerender) and not auto_render:
        log.warning("Staged renders (renaming profile or force_rerender) are only "
                    "verified and moved into place with auto_render; queued jobs "
                    "will leave their files in the staging folders.")

    # Fail before touching anything if this Resolve can't render the profile.
    probe = pm.GetCurrentProject()
    resolved = None
    if probe:
        try:
            resolved = _resolve_profile_for_project(probe, profile)
        except ProfileUnverifiable as e:
            log.warning(f"Output profile not verified up front ({e}); "
                        "relying on the per-job format/codec check")
    project, project_name, created_project = _open_render_project(pm, project_mode)
    if lut_stager is not None:
        lut_stager.project = project
    if not project:
        # Raised, not an empty result (M8): "0 rendered, 0 failed" would look
        # like a successful no-op.
        log.error(f"Could not open or create project '{project_name}'")
        raise RuntimeError(
            f"Could not create or open Resolve project '{project_name}'. "
            "Check that Resolve has a project library open and isn't showing a dialog.")

    if resolved is None:
        try:
            resolved = _resolve_profile_for_project(project, profile)
        except ProfileUnverifiable as e:
            log.warning(f"Output profile not verified ({e}); "
                        "relying on the per-job format/codec check")
            resolved = _static_profile_resolution(profile)
        except ProfileError:
            # Leave nothing behind for a render that can't happen (a reused
            # project that already existed is the user's; it stays).
            if created_project:
                try:
                    pm.CloseProject(project)
                    pm.DeleteProject(project_name)
                except Exception:
                    pass
            raise
    log.info(f"Output profile: {profile.name} ({resolved.summary})")

    if project_mode == "reuse":
        # Old jobs in the reused project would render again (and skew the
        # progress count); only this run's jobs belong in the queue.
        deleter = getattr(project, "DeleteAllRenderJobs", None)
        if deleter is not None:
            try:
                deleter()
            except Exception as e:
                log.warning(f"Could not clear old render jobs in '{project_name}': {e}")

    pool = project.GetMediaPool()
    root = pool.GetRootFolder()
    results = []
    # Track total frames per timeline for render FPS calculation
    timeline_frames: Dict[str, int] = {}

    # Authoritatively (re)assign per-card proxy directories for the ACTUAL
    # output_mode/output_base now that the mode is known (HOLE 1). This makes
    # render write to the same card-scoped dirs detection/cleanup target, and
    # guarantees distinct cards get distinct dirs in custom_root too.
    # Specs from prepare_render already carry each card's final dir (decided
    # over the full card set); re-deciding from this subset could differ.
    if not (specs and all(s.proxy_dir_final for s in specs)):
        _finalize_spec_proxy_dirs(specs, output_mode, output_base, profile)

    for spec_index, spec in enumerate(specs):
        log.info(
            f"Processing {spec.timeline_name} ({spec.camera_label}): "
            f"{len(spec.clips)} clips, {spec.width}x{spec.height} @ {spec.fps}fps, "
            f"{spec.audio_channels}ch audio"
        )

        result = RenderResult(
            timeline_name=spec.timeline_name,
            card_id=spec.card_id,
            camera_label=spec.camera_label,
            output_dir="",
            source_clip_count=len(spec.clips),
            _expected_stems={Path(c.filename).stem for c in spec.clips},
            _expected_clips=list(spec.clips),
            _output_extensions=frozenset({resolved.extension}),
            _profile=profile,
            _export_audio=profile.audio_channel_mode != "none"
                          and (not profile.is_emotion_studios or spec.audio_channels > 0),
            _force_rerender=force_rerender,
        )

        if profile.is_emotion_studios:
            if not (spec.width and spec.height) or any(c.audio_channels is None for c in spec.clips):
                result.error = ("Emotion Studios Mode needs the source frame size and audio "
                                "channel count. Resolve couldn't read both for this timeline.")
                results.append(result)
                continue
            target_kbps = video_quality_value(profile, resolved.family, spec.width, spec.height, spec.fps)
            log.info("  Emotion Studios: %sx%s, target %s kbps, %s source audio channels",
                     spec.width, spec.height, target_kbps, spec.audio_channels)

        # Create bin
        # Keep source mapping separate from clips remapped by another preset
        # in the reused project.
        bin_name = (f"{spec.timeline_name} (Emotion Studios)"
                    if profile.is_emotion_studios else spec.timeline_name)
        bin_folder = pool.AddSubFolder(root, bin_name)
        if not bin_folder:
            for sf in root.GetSubFolderList():
                if sf.GetName() == bin_name:
                    bin_folder = sf
                    break
        if not bin_folder:
            bin_folder = root

        pool.SetCurrentFolder(bin_folder)

        # Import clips. A clip already in this bin (reuse mode: a retry of an
        # earlier run) may not import again, so the bin's existing items for
        # these paths fill the gap instead of failing the job.
        clip_paths = [c.path for c in spec.clips]
        imported = list(pool.ImportMedia(clip_paths) or [])
        if len(imported) < len(clip_paths):
            imported = _merge_existing_bin_items(bin_folder, clip_paths, imported)
        if not imported:
            result.error = "Failed to import media"
            results.append(result)
            continue

        # Frame rate and size go on the PROJECT before the timeline exists:
        # CreateTimelineFromClips takes the project's settings, and Resolve
        # can't change a timeline's frame rate reliably afterwards. (Once a
        # project has a timeline Resolve may lock its frame rate; the
        # timeline-level settings below then do the job.)
        fps_str = _format_resolve_fps(spec.fps)
        project_fps_ok = True
        if fps_str:
            project_fps_ok = _set_setting(project, "timelineFrameRate", fps_str)
            if not project_fps_ok:
                log.info(f"  Project frame rate not changed to {fps_str} "
                         "(locked by an existing timeline); using timeline settings")
        out_w, out_h = output_dimensions(profile, spec.width, spec.height)
        if out_w and out_h:
            _set_setting(project, "timelineResolutionWidth", str(out_w))
            _set_setting(project, "timelineResolutionHeight", str(out_h))

        # Audio layout for the profile's channel mode, also before the
        # timeline is made (its audio tracks follow each clip's mapping).
        mapping_warnings = _apply_audio_mapping(
            imported, profile.audio_channel_mode, spec.audio_channels)
        result.warnings.extend(mapping_warnings)
        for w in mapping_warnings:
            log.warning(f"  {spec.timeline_name}: {w}")

        # Resolve can take the individual-clip raster from the timeline even
        # when delivery settings specify a different size. Set both to the
        # target raster before clips are appended, while frame rate is mutable.
        timeline, tl_name, timeline_fps_ok, tl_error = _create_source_timeline(
            pool, project, spec.timeline_name, imported,
            out_w, out_h, fps_str)
        if tl_error:
            result.error = tl_error
            results.append(result)
            continue
        if fps_str and not timeline_fps_ok and not project_fps_ok:
            msg = (f"Resolve didn't set the timeline to {fps_str} fps; check the "
                   "proxies' frame rate.")
            log.warning(f"  {spec.timeline_name}: {msg}")
            result.warnings.append(msg)

        project.SetCurrentTimeline(timeline)

        # Fail-safe: never queue proxies at a frame rate other than the
        # source's. When Resolve reports the timeline's rate, it must match.
        actual_fps = _read_timeline_fps(timeline) if fps_str else None
        if actual_fps is not None and abs(actual_fps - float(spec.fps)) > _TIMELINE_FPS_TOLERANCE:
            result.error = (
                f"Resolve kept timeline '{tl_name}' at {actual_fps:g} fps but the "
                f"clips are {fps_str} fps; not queued, so no proxies come out at "
                "the wrong frame rate.")
            log.error(f"  {spec.timeline_name}: {result.error}")
            results.append(result)
            continue

        # Capture total frame count for FPS calculation during render
        try:
            start_frame = timeline.GetStartFrame()
            end_frame = timeline.GetEndFrame()
            total = (end_frame or 0) - (start_frame or 0)
            log.info(f"  Timeline '{tl_name}': frames {start_frame}-{end_frame} = {total} total")
            if total > 0:
                timeline_frames[tl_name] = total
        except Exception as e:
            log.warning(f"  Could not get frame count for '{tl_name}': {e}")

        # Viewing LUT (sidecar / custom) and exact-frame padding, both on the
        # filled timeline before the job is queued. Non-fatal: problems are
        # result warnings, the proxy still renders.
        pad_warnings: List[str] = []
        if profile.pads_to_box:
            pad_warnings = _apply_pad_scaling(timeline, out_w, out_h,
                                              spec.width, spec.height)
        for w in (_apply_luts(project, timeline, profile, lut_stager) + pad_warnings):
            result.warnings.append(w)
            log.warning(f"  {spec.timeline_name}: {w}")

        # Output directory: the finalized, card-scoped proxy dir for the actual
        # output_mode (set by _finalize_spec_proxy_dirs above). This MUST match
        # the detection/cleanup derivation so cleanup can never target a
        # different folder than render writes to (finding #49, HOLE 4), and so
        # distinct cards sharing one camera-type folder each get their OWN
        # proxy dir instead of overwriting each other (#24 #46, HOLE 1).
        proxy_dir = spec.proxy_dir or output_base
        os.makedirs(proxy_dir, exist_ok=True)
        result.output_dir = proxy_dir

        # A renaming profile renders into a private staging folder inside the
        # proxy dir: Resolve writes {stem}{ext} there (Individual Clips mode
        # has no prefix/suffix setting), and post-render verification moves
        # each verified file to {prefix}{stem}{suffix}{ext}. Same filesystem,
        # so the move is an atomic os.replace; new files never mix with (or
        # overwrite) finished proxies until they're verified.
        # force_rerender stages too, so the clips' existing proxies are only
        # replaced by verified new files (never truncated by a failed render).
        target_dir = proxy_dir
        if (profile.renames_output or force_rerender or profile.resolution != "source"
                or profile.is_emotion_studios):
            # Unique per job (H4): two same-named timelines (two cards with
            # the same reel) sharing a proxy dir never share a staging folder.
            staging = Path(proxy_dir) / _staging_dir_name(
                spec.timeline_name, spec_index, spec.card_folder)
            staging.mkdir(parents=True, exist_ok=True)
            _clear_staging(staging)
            target_dir = str(staging)
            result._staging_dir = target_dir

        # Load Premiere XML preset
        try:
            presets = project.GetRenderPresetList()
        except Exception as e:
            log.warning(f"  Could not list render presets: {e}")
            presets = []
        preset = _select_premiere_preset(presets)
        if preset is None:
            msg = ("No Premiere XML render preset found in Resolve; rendered with "
                   "the profile's settings on Resolve's current preset.")
            log.warning(f"  {spec.timeline_name}: {msg}")
            result.warnings.append(msg)
        elif not project.LoadRenderPreset(preset):
            msg = f"Resolve didn't load the '{preset}' render preset."
            log.warning(f"  {spec.timeline_name}: {msg}")
            result.warnings.append(msg)

        # Individual clips mode
        project.SetCurrentRenderMode(0)

        # Format, codec, size, audio and bitrate from the output profile.
        # UseUniqueFilenames MUST stay False (HOLE 3): the per-card proxy
        # directories (_assign_proxy_dirs / derive_proxy_dir) are what prevent
        # cross-card overwrite, and a uniquified output stem would break
        # _post_render_cleanup's exact-stem verification. apply_to_project
        # always sets it False, whatever the profile.
        error, setting_warnings = _apply_output_profile(
            project, resolved, width=spec.width, height=spec.height,
            fps=spec.fps, target_dir=target_dir, source_has_audio=result._export_audio,
        )
        result.warnings.extend(setting_warnings)
        for w in setting_warnings:
            log.warning(f"  {spec.timeline_name}: {w}")
        if error:
            # Resolve would render a different format/codec than chosen —
            # don't queue it (fail-safe; the user picks another profile).
            log.error(f"  {spec.timeline_name}: {error}")
            result.error = error
            _drop_empty_staging(result)
            results.append(result)
            continue

        # Add to render queue
        job_id = project.AddRenderJob()
        if job_id:
            log.info(
                f"  Queued: {spec.timeline_name} -> {proxy_dir}/ ({resolved.summary})"
            )
            result.success = True
        else:
            raster = f" at {out_w}×{out_h}" if out_w and out_h else ""
            result.error = (
                f"Resolve rejected the {resolved.codec_label} render job{raster}. "
                "Check Resolve for a message or choose a different codec or frame size.")
            _drop_empty_staging(result)

        results.append(result)

    # Save project
    pm.SaveProject()

    # Summary
    queued = sum(1 for r in results if r.success)
    failed = sum(1 for r in results if not r.success)
    if lut_stager is not None:
        lut_stager.any_queued = queued > 0
    log.info(f"\n{'='*60}")
    log.info(f"RENDER QUEUE: {queued} jobs queued, {failed} failed")
    log.info(f"Project: {project_name}")
    log.info(f"{'='*60}")

    # Cancelled while the timelines were being built: start nothing.
    if auto_render and queued > 0 and cancel_check is not None and cancel_check():
        log.info("Render cancelled before it started; nothing was rendered.")
        for r in results:
            if r.success:
                r.success = False
                r.error = "Cancelled before rendering started"
            if r._staging_dir:
                try:
                    os.rmdir(r._staging_dir)    # only if still empty
                except OSError:
                    pass
        return results

    # Auto-render if requested
    if auto_render and queued > 0:
        log.info("Starting render...")
        render_started_at = time.time()
        for r in results:
            if r.success:
                r._render_started_at = render_started_at
        project.StartRendering(isInteractiveMode=False)

        max_wait = 28800  # 8 hour safety timeout
        # Poll every 0.5 s so progress, FPS and completion show up quickly.
        # The timeout and stall windows are measured on the monotonic clock,
        # so they stay 8 h / 5 min whatever the poll interval.
        poll_interval = 0.5
        wait_started = time.monotonic()
        elapsed = 0.0
        last_pct = -1
        stall_started = wait_started
        stall_time = 0.0
        total_jobs = len([r for r in results if r.success])
        render_start_time = time.time()
        # Track per-job start times and already-finished jobs (avoids polling
        # Resolve for completed timelines on every 0.5 s tick).
        job_start_times: Dict[str, float] = {}
        completed_job_details: Dict[str, dict] = {}

        cancel_requested = False
        try:
            while project.IsRenderingInProgress():
                # A cancel is honored on the next 0.5 s tick (M10), even when the
                # bridge's own StopRendering call missed this project.
                if cancel_check is not None and not cancel_requested and cancel_check():
                    cancel_requested = True
                    log.info("Render cancelled; stopping Resolve")
                    try:
                        project.StopRendering()
                    except Exception as e:
                        log.warning(f"StopRendering failed: {e}")
                # Get overall progress across all jobs — single pass, cache status
                jobs = project.GetRenderJobList()
                current_pct = 0
                completed_jobs = 0
                active_timeline = ""
                saw_rendering = False
                job_details = []
                all_done = True

                for job in (jobs or []):
                    job_id = job.get("JobId", "")
                    tl_name = job.get("TimelineName", "")
                    if job_id and job_id in completed_job_details:
                        completed_jobs += 1
                        job_details.append(completed_job_details[job_id])
                        continue

                    status = project.GetRenderJobStatus(job_id)
                    if not status:
                        all_done = False
                        continue

                    pct = status.get("CompletionPercentage", 0)
                    state = status.get("JobStatus", "")
                    eta_job_ms = status.get("EstimatedTimeRemainingInMs", 0)

                    if state == "Complete":
                        completed_jobs += 1
                        # Calculate time taken from tracked start time
                        started = job_start_times.get(tl_name, render_start_time)
                        time_taken = time.time() - started
                        detail = {
                            "name": tl_name, "status": "complete",
                            "pct": 100, "time_taken_s": round(time_taken, 1),
                        }
                        if job_id:
                            completed_job_details[job_id] = detail
                        job_details.append(detail)
                    elif state == "Rendering":
                        all_done = False
                        saw_rendering = True
                        active_timeline = tl_name

                        # Track when this job started rendering
                        if tl_name not in job_start_times:
                            job_start_times[tl_name] = time.time()

                        # Weighted progress: completed jobs + current job progress
                        if total_jobs > 0:
                            current_pct = int(((completed_jobs + pct / 100.0) / total_jobs) * 100)
                        else:
                            current_pct = pct

                        # Calculate render FPS using Resolve's own ETA estimate
                        # fps = frames_remaining / eta_seconds — matches Resolve's display
                        render_fps = 0
                        total_frames = timeline_frames.get(tl_name, 0)
                        now = time.time()

                        if total_frames > 0 and pct > 0 and eta_job_ms > 0:
                            frames_remaining = total_frames * ((100 - pct) / 100.0)
                            eta_seconds = eta_job_ms / 1000.0
                            if eta_seconds > 0:
                                render_fps = frames_remaining / eta_seconds
                        job_elapsed = now - job_start_times[tl_name]

                        job_details.append({
                            "name": tl_name, "status": "rendering",
                            "pct": pct, "time_taken_s": round(job_elapsed, 1),
                            "render_fps": round(render_fps, 1) if render_fps > 0 else None,
                        })
                    elif state in ("Failed", "Cancelled"):
                        job_details.append({
                            "name": tl_name, "status": "failed", "pct": 0,
                        })
                    else:
                        all_done = False
                        job_details.append({
                            "name": tl_name, "status": "queued", "pct": 0,
                        })

                if not saw_rendering and total_jobs > 0 and completed_jobs > 0:
                    current_pct = int((completed_jobs / total_jobs) * 100)

                # Estimate time remaining (suppress until 5% to avoid wild swings)
                elapsed_render = time.time() - render_start_time
                eta_seconds = None
                if current_pct >= 5 and current_pct < 100:
                    total_estimated = elapsed_render / (current_pct / 100.0)
                    eta_seconds = max(0, total_estimated - elapsed_render)

                # Call progress callback with rich data
                if progress_callback:
                    clip_info = f"Job {completed_jobs + 1}/{total_jobs}"
                    if active_timeline:
                        clip_info = f"{active_timeline} ({completed_jobs + 1}/{total_jobs})"
                    progress_callback(current_pct, f"Rendering: {current_pct}% — {clip_info}",
                                      job_details=job_details, eta_seconds=eta_seconds)

                # Check if all jobs are done (determined in single pass above)
                if all_done and jobs:
                    log.info("All render jobs complete")
                    if progress_callback:
                        progress_callback(100, "All render jobs complete",
                                          job_details=job_details, eta_seconds=0)
                    break

                # Detect stall (same percentage for >5 minutes)
                now_mono = time.monotonic()
                if current_pct == last_pct:
                    stall_time = now_mono - stall_started
                else:
                    stall_started = now_mono
                    stall_time = 0.0
                    last_pct = current_pct

                if stall_time > 300 and current_pct >= 95:
                    log.info(f"Render appears complete (stalled at {current_pct}%)")
                    if progress_callback:
                        progress_callback(100, "Render complete",
                                          job_details=job_details, eta_seconds=0)
                    break

                elapsed = now_mono - wait_started
                if elapsed > max_wait:
                    log.warning("Render timeout — check Resolve")
                    break

                time.sleep(poll_interval)
        except Exception as e:
            # A Resolve API failure mid-poll must not skip the checks below.
            log.warning(f"Render progress polling failed: {e}")

        log.info("Rendering complete!")

        # Verify only once Resolve has really stopped writing (M10): checking
        # (and moving staged files) under a live render would judge, or move,
        # half-written files.
        if not _wait_render_stopped(project):
            msg = ("Resolve was still rendering when the app stopped waiting; "
                   "these proxies were not verified. Re-check after Resolve finishes.")
            log.warning(msg)
            for r in results:
                if r.success:
                    r.success = False
                    r.error = msg
            return results

        # Post-render: clean up XML artifacts and verify
        for i, result in enumerate(results):
            if result.success and result.output_dir:
                results[i] = _post_render_cleanup(result)

    return results


def _wait_render_stopped(project, timeout: float = 30.0,
                         interval: float = 0.5) -> bool:
    """True once project.IsRenderingInProgress() is False (or unknown), within
    `timeout` seconds; False if Resolve is still rendering."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if not project.IsRenderingInProgress():
                return True
        except Exception:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _merge_existing_bin_items(bin_folder, paths: List[str], imported) -> list:
    """`imported` plus the bin's existing MediaPoolItems for the `paths`
    ImportMedia didn't return (Resolve skips media already in the bin, e.g. a
    retry in reuse mode). Matched by File Path, else by an unambiguous file
    name. Order follows `paths`."""
    def item_path(item):
        try:
            return str(item.GetClipProperty("File Path") or "")
        except Exception:
            try:
                props = item.GetClipProperty() or {}
                return str(props.get("File Path", "") or "")
            except Exception:
                return ""

    have = {}
    for item in imported:
        p = item_path(item)
        if p:
            have[os.path.normpath(p)] = item
    try:
        existing = list(bin_folder.GetClipList() or []) if bin_folder is not None else []
    except Exception as e:
        log.debug(f"Could not list bin clips: {e}")
        existing = []
    by_path, by_name = {}, defaultdict(list)
    for item in existing:
        p = item_path(item)
        if p:
            by_path[os.path.normpath(p)] = item
        by_name[_item_name(item)].append(item)
    names = defaultdict(int)
    for p in paths:
        names[os.path.basename(p)] += 1

    out = list(imported)
    used = {id(i) for i in out}
    for p in paths:
        key = os.path.normpath(p)
        if key in have:
            continue
        item = by_path.get(key)
        if item is None and names[os.path.basename(p)] == 1:
            cands = by_name.get(os.path.basename(p), [])
            if len(cands) == 1:
                item = cands[0]
        if item is not None and id(item) not in used:
            out.append(item)
            used.add(id(item))
    if len(out) > len(imported):
        log.info(f"  Reused {len(out) - len(imported)} clip(s) already in the bin")
    return out


def _media_by_stem(folder: Path, extensions) -> Dict[str, List[Path]]:
    out: Dict[str, List[Path]] = defaultdict(list)
    try:
        entries = list(folder.iterdir())
    except OSError:
        return out
    for f in entries:
        try:
            if f.is_file() and f.suffix.lower() in extensions:
                out[f.stem].append(f)
        except OSError:
            continue
    return out


def _delete_xml(folder: Path) -> int:
    """Delete the Premiere XML preset's .xml artifacts in a folder."""
    deleted = 0
    try:
        xml_files = list(folder.glob("*.xml"))
    except OSError:
        return 0
    for xf in xml_files:
        try:
            xf.unlink()
            deleted += 1
        except Exception as e:
            log.warning(f"Could not delete XML artifact {xf.name}: {e}")
    return deleted


def _post_render_cleanup(result: RenderResult) -> RenderResult:
    """Clean up after rendering: delete XML artifacts, verify output files.

    Verification is job-scoped — only output files whose stems match the
    expected clips for this specific render job count, not the entire folder.

    For a renaming profile (`result._staging_dir` set) the files are looked
    for in the staging folder: each verified one is moved with os.replace to
    `{prefix}{stem}{suffix}{ext}` in the proxy dir, unverified leftovers are
    deleted (they were never proxies), and the emptied staging folder removed.

    When the job exported audio, a QuickTime/MP4 proxy of a clip that has
    audio but came out with no sound track is reported in `warnings`.
    """
    output_dir = Path(result.output_dir)
    staging = Path(result._staging_dir) if result._staging_dir else None
    if not output_dir.exists() and staging is None:
        return result
    search_dir = staging if staging is not None else output_dir
    profile = result._profile
    # Unstaged force_rerender: a proxy older than the render start is the OLD
    # one, not output (2 s slack for coarse exFAT/FAT timestamps).
    stale_before = None
    if staging is None and result._force_rerender and result._render_started_at:
        stale_before = result._render_started_at - 2.0

    # Count output media files scoped to this job's expected outputs
    extensions = result._output_extensions or PROXY_OUTPUT_EXTENSIONS
    if result._expected_clips is not None:
        # Verify each clip's proxy: written, finished, and the source's length.
        by_stem = _media_by_stem(search_dir, extensions)
        verified = 0
        silent: List[str] = []
        result.failed_clips = []
        for clip in result._expected_clips:
            # Staged files carry plain source stems; final files may carry
            # the profile's prefix/suffix.
            stems = _acceptable_proxy_stems(clip, None if staging else profile)
            files = [f for s in sorted(stems) for f in by_stem.get(s, [])]
            problem = "has no proxy (nothing was written)"
            good: Optional[Path] = None
            for f in files:
                if stale_before is not None:
                    try:
                        if f.stat().st_mtime < stale_before:
                            problem = (f"{f.name} predates this render (the old "
                                       "proxy; nothing new was written)")
                            continue
                    except OSError:
                        continue
                p = _proxy_problem(f, clip, check_mtime=False, profile=profile)
                if p is None:
                    problem, good = None, f
                    break
                problem = f"{f.name} {p}"
            if good is not None and staging is not None:
                if profile is not None and profile.is_emotion_studios:
                    final = output_dir / f"{Path(clip.filename).stem}.mov"
                else:
                    final = output_dir / f"{expected_proxy_stem(profile, good.stem)}{good.suffix}"
                try:
                    os.replace(good, final)
                    good = final
                except OSError as e:
                    problem = (f"{good.name} was rendered but couldn't be renamed to "
                               f"{final.name} ({e.strerror or e})")
                    good = None
            if good is not None:
                verified += 1
                if result._export_audio and (clip.audio_channels or 0) > 0:
                    pr = probe_proxy(good)
                    if pr.audio_tracks == 0:
                        silent.append(good.name)
            else:
                result.failed_clips.append(
                    problem if files else f"{clip.filename} {problem}")
        result.output_clip_count = verified
        for line in result.failed_clips:
            log.warning(f"  {result.timeline_name}: {line}")
        if silent:
            more = f" (and {len(silent) - 3} more)" if len(silent) > 3 else ""
            msg = (f"{len(silent)} prox{'y has' if len(silent) == 1 else 'ies have'} "
                   f"no audio track although the source has audio: "
                   f"{', '.join(silent[:3])}{more}")
            result.warnings.append(msg)
            log.warning(f"  {result.timeline_name}: {msg}")
    else:
        all_media = [f for fs in _media_by_stem(search_dir, extensions).values() for f in fs]
        if result._expected_stems is not None:
            all_media = [f for f in all_media if f.stem in result._expected_stems]
        result.output_clip_count = sum(
            1 for f in all_media if probe_proxy(f).complete)

    # Delete XML artifacts from Premiere XML preset
    if output_dir.exists():
        result.xml_files_cleaned += _delete_xml(output_dir)
    if staging is not None and staging.exists():
        result.xml_files_cleaned += _delete_xml(staging)
        # Whatever is left in staging failed verification (already listed in
        # failed_clips): it isn't a proxy, so it doesn't stay.
        _clear_staging(staging)
        try:
            staging.rmdir()
        except OSError:
            log.warning(f"  {result.timeline_name}: staging folder {staging} "
                        "isn't empty; left in place")

    if result._expected_clips and result.output_clip_count == 0 and result.failed_clips:
        # Queued, but nothing usable came out: report the job as failed.
        result.success = False
        result.error = result.error or (
            f"No proxy passed verification ({len(result.failed_clips)} of "
            f"{result.source_clip_count} clips failed)")

    # Verify clip count matches
    if result.output_clip_count != result.source_clip_count:
        log.warning(
            f"  {result.timeline_name}: Output count mismatch! "
            f"Expected {result.source_clip_count}, got {result.output_clip_count}"
        )

    return result


def write_render_log(results: List[RenderResult], output_path: str,
                     cards: List[CardInfo], specs: List[TimelineSpec]):
    """Write a human-readable render log to the output directory."""
    log_path = os.path.join(output_path, f"render_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")

    lines = [
        f"Proxy Transcode Log",
        f"{'='*60}",
        f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Cards processed: {len(cards)}",
        f"Timelines created: {len(specs)}",
        f"",
    ]

    for result in results:
        status = "✅ OK" if result.success else f"❌ FAILED: {result.error}"
        lines.append(f"Card: {result.card_id} ({result.camera_label})")
        lines.append(f"  Timeline: {result.timeline_name}")
        lines.append(f"  Status: {status}")
        lines.append(f"  Source clips: {result.source_clip_count}")
        lines.append(f"  Output clips: {result.output_clip_count}")
        lines.append(f"  Output dir: {result.output_dir}")
        if result.xml_files_cleaned:
            lines.append(f"  XML artifacts removed: {result.xml_files_cleaned}")
        lines.append("")

    try:
        with open(log_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines))
        log.info(f"Render log: {log_path}")
    except Exception as e:
        log.warning(f"Could not write render log: {e}")
