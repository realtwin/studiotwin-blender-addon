# StudioTwin for Blender

Local import bridge between Blender 5.1+ and StudioTwin. The extension applies
assets from the local filesystem to Blender scenes. It does not perform network
requests, store credentials, or manage generation jobs.

The extension also captures animated RGB sequences with optional depth and
packages completed sequences for StudioTwin video workflows.

## Requirements

- Blender 5.1 or newer
- The official [Blender Lab MCP add-on](https://projects.blender.org/lab/blender_mcp)
- The hosted StudioTwin MCP configured in the AI agent

StudioTwin authentication is configured only in the AI agent's MCP settings.
This extension does not store an API key.

Blender extension manifests cannot declare another separately installed
extension as a dependency, so the official MCP add-on is installed and enabled
separately.

## Python API

The agent uploads inputs and manages generation through the hosted StudioTwin
MCP. It resolves output asset IDs, downloads the resulting presigned URLs to
the local filesystem, and passes absolute filepaths to Blender through the
official Blender MCP.

The official Blender MCP can call this stable API through
`execute_blender_code`:

```python
import importlib
import bpy

module_name = next(
    name for name in bpy.context.preferences.addons
    if name.endswith(".studiotwin")
)
studiotwin = importlib.import_module(module_name)

result = studiotwin.import_model("/absolute/path/to/generated.glb")
```

The Blender-side API provides explicit, JSON-returning operations for agent
orchestration:

```python
studiotwin.apply_environment_map(filepath)
studiotwin.import_model(filepath)
studiotwin.import_material(map_paths)
studiotwin.import_audio(filepath)
```

Environment maps support HDR and PNG files and switch every open 3D viewport to
Rendered shading. Models support GLB files. PBR materials accept `albedo`,
`heightmap`, `normals`, `roughness`, and `metalness` map paths and create a new
unassigned Blender material on every call.

## Video capture

Capture requires an interactive Blender window, an active camera and EEVEE or
Cycles. Set the scene's frame range, render dimensions and FPS before starting.

```python
scene = bpy.context.scene
options = dict(
    scene_name=scene.name,
    camera_name=scene.camera.name,
    frame_start=scene.frame_start,
    frame_end=scene.frame_end,
    include_depth=False,
)

preview = studiotwin.preview_capture(**options)
job = studiotwin.capture_image_sequence(
    **options,
    output_root="/absolute/path/to/captures",
    name="Scene capture",
)
```

Capture runs asynchronously. Keep the scene unchanged and poll from subsequent
MCP calls. Package only after completion, then check for `status="ready"` before
the agent uploads the returned archive and offset index:

```python
status = studiotwin.get_capture_status(job["captureId"])
if status["state"] == "complete":
    package = studiotwin.prepare_image_sequence(status["captureDirectory"])
```

Use `studiotwin.cancel_capture(capture_id)` to request cancellation. Captures
preserve the scene's dimensions and sampled timing, restore temporary settings
and retain their output files. No blend file is saved.

RGB is RGBA8 PNG. Set `include_depth=True` for aligned 16-bit depth PNGs:
background is 0, nearest valid surface is 1 and farthest is 65535, normalized
across the whole capture. Depth requires one enabled view layer with camera
depth of field and motion blur disabled. Custom compositors, render borders
and multiview are unsupported.

The agent checks each generation tool's resolution, FPS, frame-count and depth
requirements before capture and against the completed metadata.

## Package layout

```text
studiotwin/
|-- __init__.py
|-- importers.py
|-- capture.py
|-- capture_types.py
|-- depth.py
|-- packaging.py
`-- blender_manifest.toml
```

Build or validate the extension from the `studiotwin` directory with a
supported Blender version:

```bash
blender --command extension validate
blender --command extension build
```
