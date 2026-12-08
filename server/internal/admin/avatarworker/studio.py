"""Avatar studio worker. Each invocation writes only to its job directory."""

import argparse
import base64
import hashlib
import io
import json
import math
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import zipfile

from PIL import Image, ImageOps

from replace_model_from_fbx import FbxModelAssembler, collect, material_path, read_scene, retain
from replace_motions_from_fbx import bake, motion_samples
from transplant import EVENT_ANIMATION, MODEL, MOTION, RIG_TRANSFORM, load, load_bytes, serialize_bundle, verify_output


PORTRAITS = "main_c/chr/chr_avt_120_img.dat"
ANCHORS = {"chr_root": "root.x", "Spine1": "spine_01.x", "chr_Spine": "spine_01.x",
           "chr_Pelvis": "root.x", "chr_L_weapon_trans": "hand.l", "s_050": "hand.r"}
ART_KINDS = {"chr80": "deck", "chr81": "portrait"}
PACKAGE_LIMIT = 160 * 1024 * 1024
SPECS = Path(__file__).with_name("motion-specs.tsv")
Image.MAX_IMAGE_PIXELS = 4096 * 4096


def json_file(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def image_url(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def unpack(archive, directory):
    directory.mkdir()
    with zipfile.ZipFile(archive) as source:
        rows = source.infolist()
        if len(rows) > 256 or sum(row.file_size for row in rows) > PACKAGE_LIMIT:
            raise ValueError("素材 ZIP 超过 256 项或解压大小超过 160 MB")
        for row in rows:
            if row.is_dir():
                continue
            name = row.filename
            parts = PurePosixPath(name).parts
            allowed = name in ("model.fbx", "weapon.fbx") or (
                len(parts) == 2 and (
                    (parts[0] == "animations" and parts[1].lower().endswith(".fbx")) or
                    (parts[0] == "textures" and parts[1].lower().endswith(".png"))
                )
            )
            if (not allowed or "\\" in name or name != "/".join(parts) or
                    any(not part or part in (".", "..") or re.search(r'[:*?"<>|\x00-\x1f]', part) for part in parts)):
                raise ValueError(f"未知的素材路径：{name}")
            target = directory.joinpath(*parts)
            target = target.with_suffix(target.suffix.lower())
            target.parent.mkdir(exist_ok=True)
            with source.open(row) as incoming, target.open("xb") as output:
                shutil.copyfileobj(incoming, output)
    if not (directory / "model.fbx").is_file():
        raise ValueError("素材 ZIP 根目录缺少 model.fbx")


def template_assets(root):
    patch = root / "resources" / "patch"
    index = json_file(root / "resource-set.json")
    known = {row["path"]: row for row in index["files"]}
    for path in (MODEL, MOTION, PORTRAITS):
        relative = "resources/patch/" + path
        record = known.get(relative)
        data = (patch / path).read_bytes()
        if not record or record["bytes"] != len(data) or record["sha256"].lower() != sha(data):
            raise ValueError(f"模板文件与当前资源清单不一致：{path}")
    return patch


def original_motions(model, motions):
    presets = {}
    for line in SPECS.read_text(encoding="utf-8").splitlines():
        name, suggested, duration, wrap = line.split("\t")
        presets[name] = (suggested, float(duration), int(wrap))
    results = {}
    for source in (model, motions):
        for clip in source.objects.values():
            if clip.type.name != "AnimationClip" or not clip.peek_name().startswith("mot_"):
                continue
            raw = clip.read_typetree()
            values = [frame["time"] for key in ("m_PositionCurves", "m_RotationCurves", "m_ScaleCurves",
                                                "m_EulerCurves", "m_FloatCurves")
                      for channel in raw.get(key, ()) for frame in channel["curve"]["m_Curve"]]
            if not values or not 0 < max(values) <= 60:
                name = raw["m_Name"]
                preset = presets.get(name)
                if not preset:
                    raise ValueError(f"无法读取模板动作时长：{name}")
                values = [preset[1]]
            name = raw["m_Name"]
            results[name] = {"name": name, "duration": max(values), "wrap": raw["m_WrapMode"],
                             "suggested": presets.get(name, ("",))[0]}
    if not results:
        raise ValueError("模板内未找到 Legacy 动作")
    return list(results.values())


def art_slots(source):
    slots = {}
    for obj in source.objects.values():
        if obj.type.name != "Texture2D":
            continue
        raw = obj.read_typetree()
        name = raw["m_Name"]
        kind = ART_KINDS.get(name.lower().split("_")[0])
        if kind:
            slots[name] = (obj, raw, kind)
    if {kind for _, _, kind in slots.values()} != set(ART_KINDS.values()):
        raise ValueError("模板图片包缺少 2D 角色图或卡组头像")
    return slots


def analyse(root, job):
    assets = job / "assets"
    unpack(job / "upload.zip", assets)
    patch = template_assets(root)
    _, model = load(patch / MODEL)
    _, motions = load(patch / MOTION)
    _, images = load(patch / PORTRAITS)
    scene = read_scene(assets / "model.fbx")
    nodes = [node for node in collect(scene.nodes) if not node.is_root]
    bones = sorted({node.name for node in nodes if retain(node.mesh) is None})
    skin_count = sum(bool(len(retain(mesh.skin_deformers))) for node in nodes if (mesh := retain(node.mesh)) is not None)
    if not bones or not skin_count:
        raise ValueError("模型没有可用的蒙皮骨架，请上传已绑骨的 FBX")
    material_nodes = list(nodes)
    weapon_path = assets / "weapon.fbx"
    if weapon_path.is_file():
        weapon = read_scene(weapon_path)
        material_nodes.extend(collect(weapon.nodes))
    material_names = set()
    for node in material_nodes:
        mesh = retain(node.mesh)
        if mesh is None:
            continue
        materials = collect(node.materials)
        if not materials:
            raise ValueError(f"FBX 网格 {node.name} 没有材质")
        used = set(retain(mesh.face_material)) or {0}
        material_names.update(materials[index].name for index in used)
    missing_textures = sorted(name for name in material_names if not material_path(assets, name).is_file())
    animations = sorted(path.stem for path in (assets / "animations").glob("*.fbx"))
    slots = original_motions(model, motions)
    registered = model.objects[EVENT_ANIMATION].read_typetree()["m_Animations"]
    events = {}
    for ref in registered:
        obj = model.objects.get(ref["m_PathID"])
        if obj is None or obj.type.name != "AnimationClip":
            continue
        clip = obj.read_typetree()
        events[clip["m_Name"]] = [{"time": item["time"], "name": item["functionName"], "value": item["data"],
                                    "parameter": item["intParameter"]} for item in clip["m_Events"]]
    portraits = []
    for name, (obj, raw, kind) in art_slots(images).items():
        portrait = {"name": name, "kind": kind, "width": raw["m_Width"], "height": raw["m_Height"]}
        try:
            thumbnail = obj.read().image.convert("RGBA")
            thumbnail.thumbnail((192, 192))
            portrait["reference"] = image_url(thumbnail)
        except (ValueError, RuntimeError, NotImplementedError):
            pass
        portraits.append(portrait)
    settings = {
        "skin_root": "root" if "root" in bones else "",
        "anchors": {name: name if name in bones else bone if bone in bones else "" for name, bone in ANCHORS.items()},
        "scale": 1, "yaw": 0, "height": 0, "flip": all(bone in bones for bone in ANCHORS.values()),
        "weapon_roll": 90, "weapon_offset": [0, 0, 0],
        "motions": {slot["name"]: slot["suggested"] if slot["suggested"] in animations else "" for slot in slots},
        "art": {}, "crop": {"deck": "cover", "portrait": "contain"},
    }
    write_json(job / "analysis.json", {"base": sha((root / "resource-set.json").read_bytes()),
                                     "slots": slots, "events": events, "images": portraits, "bones": bones,
                                     "animations": animations, "skin_count": skin_count,
                                     "missing_textures": missing_textures, "weapon": weapon_path.is_file()})
    write_json(job / "options.json", settings)


def bounded(value, lower, upper):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or not lower <= value <= upper:
        raise ValueError(f"数值超出范围 {lower}～{upper}")
    return value


def validate(job, analysis, action):
    settings = json_file(job / ("options.next.json" if action == "validate" else "options.json"))
    for key, limits in {"scale": (.05, 20), "height": (-10, 10), "yaw": (-360, 360),
                        "weapon_roll": (-360, 360)}.items():
        bounded(settings[key], *limits)
    if len(settings["weapon_offset"]) != 3 or not isinstance(settings["flip"], bool):
        raise ValueError("模型旋转或武器偏移无效")
    for value in settings["weapon_offset"]:
        bounded(value, -10, 10)
    if set(settings["anchors"]) != set(ANCHORS) or any(bone not in analysis["bones"] and bone
                                                    for bone in [settings["skin_root"], *settings["anchors"].values()]):
        raise ValueError("骨骼或挂点无效")
    if set(settings["motions"]) != {record["name"] for record in analysis["slots"]} or any(
            motion not in analysis["animations"] and motion for motion in settings["motions"].values()):
        raise ValueError("动作配置与当前素材不一致")
    if set(settings["crop"]) != {"deck", "portrait"} or any(mode not in ("contain", "cover")
                                                            for mode in settings["crop"].values()):
        raise ValueError("图片裁切方式无效")
    if any(key not in ("deck", "portrait") for key in settings["art"]):
        raise ValueError("图片用途无效")
    for raw in settings["art"].values():
        if raw:
            load_png(raw)
    return settings


def load_png(encoded):
    if not isinstance(encoded, str) or not encoded.startswith("data:image/png;base64,"):
        raise ValueError("请使用透明 PNG")
    raw = base64.b64decode(encoded.split(",", 1)[1], validate=True)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("单张 PNG 不得超过 4 MB")
    with Image.open(io.BytesIO(raw)) as image:
        if image.format != "PNG" or max(image.size) > 4096:
            raise ValueError("图片应为最大 4096×4096 的 PNG")
        return image.convert("RGBA")


def fitted(image, size, mode):
    if mode == "cover":
        return ImageOps.fit(image, size, Image.Resampling.LANCZOS)
    resized = ImageOps.contain(image, size, Image.Resampling.LANCZOS)
    output = Image.new("RGBA", size)
    output.paste(resized, ((size[0] - resized.width) // 2, (size[1] - resized.height) // 2))
    return output


def configure_art(source, settings, write):
    originals = {}
    for name, (obj, raw, kind) in art_slots(source).items():
        size = raw["m_Width"], raw["m_Height"]
        encoded = settings["art"].get(kind)
        if not encoded:
            if write:
                raise ValueError("请配置 2D 状态角色图和卡组编辑头像")
            continue
        image = fitted(load_png(encoded), size, settings["crop"][kind])
        if not write:
            originals[name] = image_url(image)
            continue
        data = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes()
        raw.update({"m_TextureFormat": 4, "m_MipCount": 1, "m_CompleteImageSize": len(data), "image data": data})
        if "m_StreamData" in raw:
            raw["m_StreamData"] = {"offset": 0, "size": 0, "path": ""}
        obj.save_typetree(raw)
    return originals


def model_paths(assembler):
    paths = {}
    for pid, (_, _, name, parent, _, _, _) in assembler.nodes.items():
        paths[pid] = paths[parent] + "/" + name if parent in paths else name
    return paths


def pack_bytes(raw):
    return base64.b64encode(bytes(raw)).decode("ascii")


def preview(job, assembler, paths, motion, source, duration, collection):
    samples = motion_samples(source, duration, set(paths.values())) if source else {}
    ids = list(assembler.nodes)
    lookup = {pid: index + 1 for index, pid in enumerate(ids)}
    rig = assembler.target.objects[RIG_TRANSFORM].read_typetree()
    root = [list(rig[key][axis] for axis in axes) for key, axes in (
        ("m_LocalPosition", "xyz"), ("m_LocalRotation", "xyzw"), ("m_LocalScale", "xyz")
    )]
    nodes = [{"parent": -1, "rest": root}]
    for pid, (_, _, _, parent, local, _, _) in assembler.nodes.items():
        nodes.append({"parent": lookup.get(parent, 0), "rest": [list(value) for value in local],
                      "frames": samples.get(paths[pid], ())})
    meshes = []
    for pid, raw, bones, names in assembler.preview_meshes:
        weights = [part[f"weight[{i}]"] for part in raw["m_Skin"] for i in range(4)]
        joints = [part[f"boneIndex[{i}]"] for part in raw["m_Skin"] for i in range(4)]
        meshes.append({"node": lookup[pid], "bones": [lookup[bone] for bone in bones],
                       "bind": [[part[f"e{row}{column}"] for column in range(4) for row in range(4)]
                                for part in raw["m_BindPose"]],
                       "weights": pack_bytes(struct.pack(f"<{len(weights)}f", *weights)),
                       "joints": pack_bytes(struct.pack(f"<{len(joints)}H", *joints)),
                       "vertices": pack_bytes(raw["m_VertexData"]["m_DataSize"]),
                       "indices": pack_bytes(raw["m_IndexBuffer"]),
                       "parts": [{"name": name, "offset": sub["firstByte"], "count": sub["indexCount"]}
                                 for name, sub in zip(names, raw["m_SubMeshes"])]})
    textures = {}
    for name, file in assembler.images.items():
        with Image.open(file) as image:
            thumb = image.convert("RGBA")
            thumb.thumbnail((1024, 1024))
            textures[name] = image_url(thumb)
    write_json(job / "preview.json", {"motion": motion, "duration": duration, "nodes": nodes,
                                    "meshes": meshes, "textures": textures, "art": collection})


def build(root, job, action, motion):
    info = json_file(job / "analysis.json")
    settings = validate(job, info, action)
    if action == "validate":
        return
    if sha((root / "resource-set.json").read_bytes()) != info["base"]:
        raise ValueError("服务器的资源基准已变更，请重新导入素材")
    patch = root / "resources" / "patch"
    model_bundle, model = load(patch / MODEL)
    art_bundle, art = load(patch / PORTRAITS)
    assets = job / "assets"
    assembler = FbxModelAssembler(model, assets, settings)
    assembler.emit()
    paths = model_paths(assembler)
    sources = {}
    for slot in info["slots"]:
        name = slot["name"]
        mapped = settings["motions"][name]
        sources[name] = (assets / "animations" / (mapped + ".fbx") if mapped else None,
                         slot["duration"], slot["wrap"])
    if action == "preview":
        source, duration, _ = sources[motion] if motion else (None, 1, 0)
        preview(job, assembler, paths, motion, source, duration, configure_art(art, settings, False))
        return
    missing = [name for name, (source, _, _) in sources.items() if source is None]
    if missing:
        raise ValueError("尚未配置动作：" + "、".join(missing))
    motion_bundle, motions = load(patch / MOTION)
    baked = bake(model, motions, sources, set(paths.values()))
    configure_art(art, settings, True)
    result = {}
    for name, bundle in ((MODEL, model_bundle), (MOTION, motion_bundle), (PORTRAITS, art_bundle)):
        result[name], _ = serialize_bundle(bundle, scrambled=False)
    _, original = load(patch / MODEL)
    report = verify_output(original, result[MODEL], result[MOTION], baked)
    _, packed_art = load_bytes(result[PORTRAITS], PORTRAITS)
    if set(art_slots(packed_art)) != set(art_slots(art)):
        raise ValueError("打包后 2D 图片登记不一致")
    output = job / "export"
    output.mkdir()
    for name, raw in result.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    write_json(output / "report.json", report)


def main():
    args = argparse.ArgumentParser()
    args.add_argument("action", choices=("import", "validate", "preview", "export"))
    args.add_argument("root", type=Path)
    args.add_argument("job", type=Path)
    args.add_argument("--motion", default="")
    config = args.parse_args()
    if config.action == "import":
        analyse(config.root, config.job)
    else:
        build(config.root, config.job, config.action, config.motion)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError) as error:
        raise SystemExit(str(error))
