"""Local RGB/depth jobs driven by Blender's main loop and render handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from array import array
import json
import math
from pathlib import Path
import struct
from typing import Any
from uuid import uuid4

import bpy

from .capture_types import CaptureRequest, FrameRange, FrameRate, sequence_metadata
from .depth import valid_depth, write_gray16


_jobs: dict[str, "_Job"] = {}
_active: str | None = None
_TERMINAL = {"complete", "cancelled", "error"}
_RENDER_FIELDS = ("filepath", "use_file_extension", "use_sequencer", "use_compositing")
# Restore the media mode before its dependent format enum.
_FORMAT_FIELDS = ("media_type", "file_format", "color_mode", "color_depth", "color_management")


def _write_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _camera_markers(scene, request, camera) -> None:
    # Include the last marker before the range: its binding remains in effect.
    bound = [m for m in scene.timeline_markers if m.camera is not None]
    previous = [m for m in bound if m.frame <= request.frames.start]
    relevant = [m for m in bound if request.frames.start < m.frame <= request.frames.end]
    if previous:
        last = max(m.frame for m in previous)
        relevant += [m for m in previous if m.frame == last]
    if any(m.camera != camera for m in relevant):
        raise ValueError("Camera markers select a different camera within the capture interval")


def _settings(scene) -> tuple:
    """Detect relevant setting changes between frames, without serializing the scene."""
    r = scene.render
    return (r.engine, r.resolution_x, r.resolution_y, r.resolution_percentage,
            r.fps, r.fps_base, r.use_border, r.use_multiview, r.use_stamp,
            r.frame_map_old, r.frame_map_new, scene.compositing_node_group,
            scene.view_settings.view_transform, scene.view_settings.look,
            scene.view_settings.exposure, scene.view_settings.gamma,
            scene.display_settings.display_device, scene.unit_settings.scale_length)


def _depth_layer(scene, camera):
    layers = [layer for layer in scene.view_layers if layer.use]
    if len(layers) != 1:
        raise ValueError("RGB+depth capture requires exactly one enabled view layer")
    if camera.data.dof.use_dof or scene.render.use_motion_blur:
        raise ValueError("Disable camera depth of field and motion blur for aligned depth capture")
    return layers[0]


def _preflight(request):
    if bpy.app.background or bpy.context.window is None:
        raise ValueError("Capture requires an interactive Blender window")
    scene = bpy.data.scenes.get(request.scene_name)
    if scene is None:
        raise ValueError(f"Scene not found: {request.scene_name}")
    camera = scene.objects.get(request.camera_name)
    if camera is None or camera.type != 'CAMERA':
        raise ValueError(f"Camera not found in scene: {request.camera_name}")
    if camera.data.type not in {'PERSP', 'ORTHO'}:
        raise ValueError("Only perspective and orthographic cameras are supported")
    r = scene.render
    if r.engine not in {'BLENDER_EEVEE', 'CYCLES'}:
        raise ValueError("Capture supports Eevee and Cycles only")
    if r.use_border or r.use_multiview or r.use_stamp:
        raise ValueError("Disable render border, multiview and burned-in stamps before capture")
    if r.frame_map_old != r.frame_map_new:
        raise ValueError("Disable render time remapping before capture")
    if scene.compositing_node_group is not None:
        raise ValueError("Custom compositor capture is not supported yet; use a scene without a compositor")
    if scene.display_settings.display_device != 'sRGB':
        raise ValueError("RGB capture currently requires an sRGB display device")
    if not any(layer.use for layer in scene.view_layers):
        raise ValueError("Enable at least one render view layer")
    if request.include_depth:
        _depth_layer(scene, camera)
    # Blender's RNA exposes the engine's integer source-frame bounds.
    prop = scene.bl_rna.properties['frame_current']
    if request.frames.start < prop.hard_min or request.frames.end > prop.hard_max:
        raise ValueError("Source frames exceed this Blender version's supported range")
    _camera_markers(scene, request, camera)
    rate = FrameRate.from_blender(r.fps, r.fps_base).sampled(request.frames.step)
    width = max(1, r.resolution_x * r.resolution_percentage // 100)
    height = max(1, r.resolution_y * r.resolution_percentage // 100)
    metadata = sequence_metadata(name=request.name, frame_rate=rate,
        frame_count=request.frames.count, width=width, height=height)
    return scene, camera, metadata


@dataclass
class _Job:
    request: CaptureRequest
    scene: Any
    camera: Any
    metadata: dict[str, Any]
    directory: Path
    capture_id: str
    state: str = "queued"
    completed: int = 0
    cancel_requested: bool = False
    event: str | None = None
    error: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=lambda: [
        "Capture changes the transient Render Result and may mark the blend as modified; no blend is saved."])
    snapshot: dict[str, Any] = field(default_factory=dict)
    expected: tuple = ()
    callback: Any = None
    handlers: list = field(default_factory=list)
    in_flight: bool = False
    depth_group: Any = None
    depth_output: Any = None
    normalized: int = 0
    min_depth: float = math.inf
    max_depth: float = -math.inf

    def result(self) -> dict[str, Any]:
        value = dict(captureId=self.capture_id, state=self.state,
            captureDirectory=str(self.directory), completedFrames=self.completed,
            totalFrames=self.request.frames.count, phase=self.state,
            cancelRequested=self.cancel_requested, warnings=list(self.warnings),
            error=self.error, frameRate=self.metadata['frameRate'],
            width=self.metadata['width'], height=self.metadata['height'],
            passes=['rgb', 'depth'] if self.request.include_depth else ['rgb'])
        if self.request.include_depth:
            value['normalizedFrames'] = self.normalized
        if self.state == 'complete':
            value['metadataPath'] = str(self.directory / 'metadata.json')
        return value

    def persist(self):
        record = self.result()
        record['provenance'] = self.metadata['provenance']
        _write_json(self.directory / 'capture.json', record)

    def restore(self):
        if not self.snapshot:
            return
        scene = self.scene
        # Try every restoration even when an individual datablock was deleted.
        errors = []
        actions = [lambda: scene.frame_set(self.snapshot['frame'], subframe=self.snapshot['subframe']),
                   lambda: setattr(scene, 'camera', self.snapshot['camera'])]
        for name, value in self.snapshot['render'].items():
            actions.append(lambda n=name, v=value: setattr(scene.render, n, v))
        for name, value in self.snapshot['format'].items():
            actions.append(lambda n=name, v=value: setattr(scene.render.image_settings, n, v))
        if self.request.include_depth:
            actions.append(lambda: setattr(scene, 'compositing_node_group', self.snapshot['compositor']))
            layer, pass_z = self.snapshot['depth_pass']
            actions.append(lambda: setattr(layer, 'use_pass_z', pass_z))
        if self.depth_group is not None:
            actions.append(lambda: bpy.data.node_groups.remove(self.depth_group))
        for action in actions:
            try:
                action()
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError("Could not restore all capture settings: " + '; '.join(errors))

    def prepare_depth(self):
        layer = next(layer for layer in self.scene.view_layers if layer.use)
        self.snapshot['compositor'] = self.scene.compositing_node_group
        self.snapshot['depth_pass'] = (layer, layer.use_pass_z)
        layer.use_pass_z = True
        group = bpy.data.node_groups.new('STCaptureDepth_' + self.capture_id, 'CompositorNodeTree')
        self.depth_group = group
        self.scene.compositing_node_group = group
        layers = group.nodes.new('CompositorNodeRLayers')
        layers.scene = self.scene
        layers.layer = layer.name
        group.interface.new_socket(name='Image', in_out='OUTPUT', socket_type='NodeSocketColor')
        output = group.nodes.new('NodeGroupOutput')
        group.links.new(layers.outputs['Image'], output.inputs['Image'])
        self.depth_output = group.nodes.new('CompositorNodeOutputFile')
        self.depth_output.file_output_items.new('FLOAT', 'Depth')
        self.depth_output.format.media_type = 'IMAGE'
        self.depth_output.format.file_format = 'OPEN_EXR'
        self.depth_output.format.color_depth = '32'
        self.depth_output.save_as_render = False
        self.depth_output.file_name = 'depth'
        group.links.new(layers.outputs['Depth'], self.depth_output.inputs[0])

    def read_depth(self):
        folder = self.directory / '_depth_raw' / f'frame_{self.completed:06d}'
        files = list(folder.glob('*.exr'))
        if len(files) != 1:
            raise ValueError(f"Expected one raw depth EXR for frame {self.completed}, found {len(files)}")
        image = bpy.data.images.load(str(files[0]), check_existing=False)
        try:
            width, height = self.metadata['width'], self.metadata['height']
            if tuple(image.size) != (width, height):
                raise ValueError('Raw depth dimensions do not match RGB')
            pixels = array('f', [0]) * (width * height * image.channels)
            image.pixels.foreach_get(pixels)
            values = pixels[::image.channels]
        finally:
            bpy.data.images.remove(image)
        for i, value in enumerate(values):
            if valid_depth(value, engine=self.scene.render.engine, version=bpy.app.version,
                           clip_end=self.camera.data.clip_end):
                self.min_depth = min(self.min_depth, value)
                self.max_depth = max(self.max_depth, value)
            else:
                values[i] = math.nan
        # Spool one frame at a time; no full-shot pixel array in memory. Native
        # float files are local intermediates and never portable archive members.
        with (folder / 'filtered.f32').open('wb') as stream:
            values.tofile(stream)

    def normalize_depth(self):
        if not math.isfinite(self.min_depth):
            self.finish('error', 'NO_VALID_DEPTH', 'No valid surface depth in the capture')
            return None
        if self.normalized == 0:
            if self.min_depth == self.max_depth:
                self.warnings.append('Flat depth range: valid pixels map to 1; invalid/background pixels map to 0.')
            depth_meta = sequence_metadata(name=self.request.name,
                frame_rate=FrameRate(**{k: self.metadata['frameRate'][k] for k in ('numerator','denominator')}),
                frame_count=self.request.frames.count, width=self.metadata['width'],
                height=self.metadata['height'], depth_range=(self.min_depth, self.max_depth))
            self.metadata['depthSequence'] = depth_meta['depthSequence']
        values = array('f')
        raw = self.directory / '_depth_raw' / f'frame_{self.normalized:06d}' / 'filtered.f32'
        with raw.open('rb') as stream:
            values.frombytes(stream.read())
        write_gray16(self.directory / 'depth' / f'frame_{self.normalized:06d}.png', values,
            self.metadata['width'], self.metadata['height'], self.min_depth, self.max_depth)
        self.normalized += 1
        self.persist()
        if self.normalized == self.request.frames.count:
            self.finish('complete')
            return None
        return 0.1

    def finish(self, state, code=None, message=None):
        global _active
        self.state = state
        if code:
            self.error = dict(code=code, message=message, retryable=False)
        for collection, callback in self.handlers:
            if callback in collection:
                collection.remove(callback)
        self.handlers.clear()
        try:
            self.restore()
        except Exception as exc:
            self.state = 'error'
            self.error = dict(code='RESTORE_FAILED', message=str(exc), retryable=False)
        try:
            if self.state == 'complete':
                _write_json(self.directory / 'metadata.json', self.metadata)
            self.persist()
        except Exception as exc:
            self.state = 'error'
            self.error = dict(code='IO_ERROR', message=str(exc), retryable=False)
            # Keep successful images. An incomplete/failed job never reports metadataPath.
            try:
                self.persist()
            except OSError:
                self.warnings.append("Could not persist terminal status; disk record is incomplete.")
        finally:
            _active = None

    def check_image(self):
        path = self.directory / 'rgb' / f'frame_{self.completed:06d}.png'
        with path.open('rb') as stream:
            header = stream.read(33)
        if (len(header) != 33 or header[:8] != b'\x89PNG\r\n\x1a\n'
                or header[12:16] != b'IHDR'):
            raise ValueError(f"Invalid rendered PNG: {path.name}")
        width, height, bits, color = struct.unpack('>IIBB', header[16:26])
        if (width, height, bits, color) != (self.metadata['width'], self.metadata['height'], 8, 6):
            raise ValueError(f"Rendered PNG dimensions/format mismatch: {path.name}")

    def tick(self):
        try:
            if self.state in _TERMINAL:
                return None
            if bpy.app.is_job_running('RENDER'):
                return 0.1
            if self.in_flight:
                if self.event == 'cancelled':
                    self.finish('cancelled')
                    return None
                if self.event != 'complete':
                    raise RuntimeError("Render ended without a completion event")
                self.check_image()
                if self.request.include_depth:
                    self.read_depth()
                self.completed += 1
                self.in_flight = False
                self.event = None
                self.persist()
            if self.cancel_requested:
                self.finish('cancelled')
                return None
            if self.state == 'normalizing':
                return self.normalize_depth()
            if self.completed == self.request.frames.count:
                if self.request.include_depth:
                    self.state = 'normalizing'
                    self.persist()
                    return 0.1
                self.finish('complete')
                return None
            if _settings(self.scene) != self.expected:
                self.finish('error', 'SCENE_CHANGED', 'Capture settings changed during the job')
                return None
            _camera_markers(self.scene, self.request, self.camera)
            self.state = 'capturing'
            self.scene.frame_set(self.request.frames.source_frame(self.completed))
            self.scene.camera = self.camera
            # Animation/drivers may change settings only when the source frame
            # is evaluated. Reject before rendering even the first such frame.
            if _settings(self.scene) != self.expected:
                self.finish('error', 'SCENE_CHANGED', 'Capture settings changed at the evaluated source frame')
                return None
            if self.request.include_depth:
                layer = _depth_layer(self.scene, self.camera)
                if layer != self.snapshot['depth_pass'][0] or not layer.use_pass_z:
                    raise ValueError('The selected depth view layer or Z-pass setting changed')
            r = self.scene.render
            r.filepath = str(self.directory / 'rgb' / f'frame_{self.completed:06d}.png')
            r.use_file_extension = True
            r.use_sequencer = False
            r.use_compositing = False
            if self.request.include_depth:
                folder = self.directory / '_depth_raw' / f'frame_{self.completed:06d}'
                folder.mkdir(parents=True)
                self.depth_output.directory = str(folder)
                r.use_compositing = True
            settings = r.image_settings
            settings.media_type = 'IMAGE'
            settings.file_format = 'PNG'
            settings.color_mode = 'RGBA'
            settings.color_depth = '8'
            settings.color_management = 'FOLLOW_SCENE'
            self.persist()
            self.in_flight = True
            response = bpy.ops.render.render('INVOKE_DEFAULT', write_still=True, scene=self.scene.name)
            if 'CANCELLED' in response:
                self.event = 'cancelled'
            elif 'FINISHED' in response:
                self.event = 'complete'
            elif 'RUNNING_MODAL' not in response:
                raise RuntimeError(f"Unexpected render response: {response}")
            return 0.1
        except Exception as exc:
            code = 'IO_ERROR' if isinstance(exc, OSError) else 'RENDER_FAILED'
            self.finish('error', code, str(exc))
            return None


def capture_image_sequence(*, scene_name: str, camera_name: str, frame_start: int,
        frame_end: int, output_root: str, name: str, frame_step: int = 1,
        include_depth: bool = False) -> dict[str, Any]:
    """Start an interactive local RGB/optional-depth job; poll its captureId."""
    global _active
    if _active is not None or bpy.app.is_job_running('RENDER'):
        raise ValueError("BUSY: another capture or render is active")
    request = CaptureRequest(scene_name, camera_name, FrameRange(frame_start, frame_end, frame_step),
                             output_root, name, include_depth)
    scene, camera, metadata = _preflight(request)
    capture_id = str(uuid4())
    directory = Path(output_root).resolve() / capture_id
    directory.mkdir(parents=True, exist_ok=False)
    (directory / 'rgb').mkdir()
    if include_depth:
        (directory / 'depth').mkdir()
    metadata['provenance'] = dict(host='blender', blenderVersion=bpy.app.version_string,
        extensionVersion='0.1.0', captureId=capture_id, scene=scene.name, camera=camera.name,
        engine=scene.render.engine, sourceFrameStart=frame_start, sourceFrameEnd=frame_end,
        sourceFrameStep=frame_step, lastSourceFrame=request.frames.source_frame(request.frames.count-1),
        sourceFps=scene.render.fps, sourceFpsBase=scene.render.fps_base,
        unitScale=scene.unit_settings.scale_length, projection=camera.data.type,
        viewTransform=scene.view_settings.view_transform, look=scene.view_settings.look,
        exposure=scene.view_settings.exposure, gamma=scene.view_settings.gamma)
    if include_depth:
        metadata['provenance']['sourceDepthInterpretation'] = 'blender_native_z_pass'
        metadata['provenance']['depthBackgroundPolicy'] = 'nonfinite/nonpositive/1e10; Eevee 5.1 far-clip sentinel with 1e-5 tolerance'
    job = _Job(request, scene, camera, metadata, directory, capture_id)
    job.snapshot = dict(frame=scene.frame_current, subframe=scene.frame_subframe, camera=scene.camera,
        render={k: getattr(scene.render, k) for k in _RENDER_FIELDS},
        format={k: getattr(scene.render.image_settings, k) for k in _FORMAT_FIELDS})
    def on_complete(render_scene, *args):
        if render_scene == scene and job.in_flight:
            job.event = 'complete'
    def on_cancel(render_scene, *args):
        if render_scene == scene and job.in_flight:
            job.event = 'cancelled'
    job.handlers = [(bpy.app.handlers.render_complete, on_complete),
                    (bpy.app.handlers.render_cancel, on_cancel)]
    job.callback = job.tick
    _jobs[capture_id] = job
    _active = capture_id
    try:
        if include_depth:
            job.prepare_depth()
        job.expected = _settings(scene)
        job.persist()
        for collection, callback in job.handlers:
            collection.append(callback)
        bpy.app.timers.register(job.callback, first_interval=0.1)
    except Exception as exc:
        job.finish('error', 'START_FAILED', str(exc))
    return job.result()


def preview_capture(*, scene_name: str, camera_name: str,
        frame_start: int, frame_end: int, frame_step: int = 1,
        include_depth: bool = False) -> dict[str, Any]:
    """Validate and describe a capture without rendering or changing the scene.

    Invalid capture settings raise the same exceptions as capture start. This
    checks local capture support only; generation-model policy belongs to the
    caller. Start repeats preflight, so a preview does not reserve scene state.
    """
    request = CaptureRequest(scene_name, camera_name, FrameRange(frame_start, frame_end, frame_step),
                             str(Path.cwd().resolve()), 'Capture preview', include_depth)
    scene, camera, metadata = _preflight(request)
    rate = metadata['frameRate']
    return dict(status='ready', scene=scene.name, camera=camera.name,
        engine=scene.render.engine, width=metadata['width'], height=metadata['height'],
        frameCount=request.frames.count, frameRate=rate,
        passes=['rgb', 'depth'] if include_depth else ['rgb'],
        sourceFrameStart=frame_start, sourceFrameEnd=frame_end, sourceFrameStep=frame_step,
        lastSourceFrame=request.frames.source_frame(request.frames.count - 1),
        durationSeconds=request.frames.count * rate['denominator'] / rate['numerator'],
        sampleSpanSeconds=(request.frames.count - 1) * rate['denominator'] / rate['numerator'])


def get_capture_status(capture_id: str) -> dict[str, Any]:
    """Read in-memory status; capture.json persists progress across process exits."""
    if capture_id not in _jobs:
        raise ValueError("Unknown capture ID in this Blender session; inspect its local capture.json")
    return _jobs[capture_id].result()


def cancel_capture(capture_id: str) -> dict[str, Any]:
    """Request cancellation after the current frame. Esc can interrupt rendering."""
    if capture_id not in _jobs:
        raise ValueError("Unknown capture ID in this Blender session")
    job = _jobs[capture_id]
    if job.state not in _TERMINAL:
        job.cancel_requested = True
    return job.result()


def shutdown() -> None:
    """On extension disable, let any in-flight render finish before cleanup."""
    if _active is not None:
        cancel_capture(_active)
