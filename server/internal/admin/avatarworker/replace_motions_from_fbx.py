"""Bake FBX node transforms into the original player's Legacy clip schema."""

import math
import ufbx

from replace_model_from_fbx import collect, retain


LOAD_OPTIONS = dict(
    target_axes=ufbx.axes_left_handed_y_up,
    target_unit_meters=1.0,
    space_conversion=ufbx.SpaceConversion.ADJUST_TRANSFORMS,
)
SAMPLE_RATE = 30
GROUPS = (
    ("m_PositionCurves", "translation", ("x", "y", "z")),
    ("m_RotationCurves", "rotation", ("x", "y", "z", "w")),
    ("m_ScaleCurves", "scale", ("x", "y", "z")),
)


def sample_source(fbx, frames):
    scene = retain(ufbx.load_file(str(fbx), **LOAD_OPTIONS))
    nodes = collect(scene.nodes)
    stacks = collect(scene.anim_stacks)
    if len(stacks) != 1:
        raise ValueError(f"{fbx.name}: expected one baked animation")
    stack = stacks[0]
    anim = retain(stack.anim)
    targets = {}
    for node in nodes:
        if node.is_root:
            continue
        ancestry = []
        current = node
        while not current.is_root:
            ancestry.append(current.name)
            current = retain(current.parent)
        path = "/".join(reversed(ancestry))
        if retain(node.mesh) is None:
            targets[path] = node
    paths = {path: [] for path in targets}
    for frame in range(frames + 1):
        seconds = stack.time_begin + (stack.time_end - stack.time_begin) * frame / frames
        for path, node in targets.items():
            transform = node.evaluate_transform(anim, seconds)
            paths[path].append(tuple(tuple(getattr(transform, prop)) for _, prop, _ in GROUPS))
    return paths


def channels(samples, duration, group_index, axes):
    for path, values in samples.items():
        values = [pose[group_index] for pose in values]
        if len(axes) == 4:
            for index in range(1, len(values)):
                if sum(a * b for a, b in zip(values[index - 1], values[index])) < 0:
                    values[index] = tuple(-component for component in values[index])
        if not all(math.isfinite(component) for row in values for component in row):
            raise ValueError(f"Invalid value on animated transform {path}")
        if all(value == values[0] for value in values[1:]):
            values = [values[0], values[-1]]
        last = len(values) - 1
        slope = dict.fromkeys(axes, 0.0)
        yield {
            "path": path,
            "curve": {
                "m_Curve": [
                    {"time": duration * frame / last, "value": dict(zip(axes, value)),
                     "inSlope": slope, "outSlope": slope}
                    for frame, value in enumerate(values)
                ],
                "m_PreInfinity": 2,
                "m_PostInfinity": 2,
                "m_RotationOrder": 4,
            },
        }


def motion_samples(source, duration, valid_paths):
    frames = max(1, round(duration * SAMPLE_RATE))
    samples = sample_source(source, frames)
    mapped = {"CustomAppearance/" + path: values for path, values in samples.items()
              if "CustomAppearance/" + path in valid_paths}
    if not mapped:
        raise ValueError(f"{source.name} 没有可绑定的活动骨骼，请使用与模型相同骨架的动作")
    return mapped


def bake(model_file, motion_file, sources, valid_paths):
    converted = {}
    for serialized in (model_file, motion_file):
        for clip in serialized.objects.values():
            if clip.type.name != "AnimationClip" or not clip.peek_name().startswith("mot_"):
                continue
            original = clip.read_typetree()
            name = original["m_Name"]
            if name not in converted:
                source, duration, mode = sources[name]
                samples = motion_samples(source, duration, valid_paths)
                replacement = {
                    key: list(channels(samples, duration, group_index, axes))
                    for group_index, (key, _, axes) in enumerate(GROUPS)
                }
                replacement.update(
                    m_Legacy=True, m_Compressed=False, m_UseHighQualityCurve=True,
                    m_SampleRate=SAMPLE_RATE, m_WrapMode=mode,
                    m_CompressedRotationCurves=[], m_EulerCurves=[], m_FloatCurves=[], m_PPtrCurves=[],
                )
                converted[name] = replacement
            original.update(converted[name])
            clip.save_typetree(original)
    if set(converted) != set(sources):
        raise ValueError(f"模板动作登记发生变化：{set(converted) ^ set(sources)}")
    return sorted(converted)
