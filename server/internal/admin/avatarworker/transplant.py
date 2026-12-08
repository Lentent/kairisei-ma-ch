"""Read, write and check the original Android Legacy bundle format."""

import hashlib
import zlib

import UnityPy
from UnityPy.files.ObjectReader import ObjectReader
from UnityPy.files.SerializedFile import SerializedFile


MODEL = "main_c/chr/chr_avt_120_mdl.dat"
MOTION = "main_n/chr/chr_avt_120_anm.dat"
SCRAMBLE_KEY = (1, 205, 69, 137, 103, 171, 35, 239)
MODEL_COMPONENTS = {"Transform", "GameObject", "MeshRenderer", "MeshFilter", "SkinnedMeshRenderer", "Mesh",
                    "Material", "Texture2D", "Animation"}
MATERIAL_TEMPLATE = 3344553253567690607
TEXTURE_TEMPLATE = -2412297729455383283
MESH_TEMPLATE = 8100761612610452747
RIG_TRANSFORM = 1074781761320864835
OLD_SHADOW = -4136520040458629117
EVENT_ANIMATION = 1484487838291657879
EVENT_REGISTRATION = -252097195098565666


def load_bytes(data, label):
    if not data.startswith(b"UnityFS"):
        data = bytes((value - SCRAMBLE_KEY[index % len(SCRAMBLE_KEY)]) % 256
                     for index, value in enumerate(data))
    if not data.startswith(b"UnityFS"):
        raise ValueError(f"Not a UnityFS bundle: {label}")
    env = UnityPy.load(data)
    bundle, = env.files.values()
    sf, = (f for f in bundle.files.values() if isinstance(f, SerializedFile))
    return bundle, sf


def load(path):
    return load_bytes(path.read_bytes(), str(path))


def pointer(path_id):
    return {"m_FileID": 0, "m_PathID": path_id}


class ModelTransplant:
    def __init__(self, target):
        self.target = target
        types = {entry.type.name: entry for entry in target.objects.values() if entry.type.name in MODEL_COMPONENTS}
        types.update(Mesh=target.objects[MESH_TEMPLATE], Texture2D=target.objects[TEXTURE_TEMPLATE],
                     Material=target.objects[MATERIAL_TEMPLATE])
        self.templates = types
        self.next_id = max(0, *target.objects) + 1
        self.added = []

    def allocate(self, kind):
        template = self.templates[kind]
        pid = self.next_id
        self.next_id += 1
        clone = ObjectReader(self.target, template.reader, pid, template.type_id, template.serialized_type,
                             template.class_id, template.type, template.byte_start, template.byte_size,
                             template.is_destroyed, template.is_stripped)
        self.target.objects[pid] = clone
        self.added.append(pid)
        return clone

def register_model_dependencies(target, added, old_wrapper=0):
    part_table, = (entry for entry in target.objects.values()
                   if entry.type.name == "TextAsset" and entry.peek_name() == "avt_120_00.csv")
    text = part_table.read_typetree()
    expected = [line.strip() for line in text["m_Script"].splitlines() if line.strip()]
    if not old_wrapper and (len(expected) != 2 or not any("attr_120_00_999_00000" in line for line in expected)):
        raise ValueError(f"Unexpected original parts list: {expected}")
    if old_wrapper and expected:
        raise ValueError("上次生成的模型与模板部件表不一致")
    # Runtime would otherwise attach the old skin and sword on top of the donor's direct renderers.
    text["m_Script"] = ""
    part_table.save_typetree(text)
    asset_bundle, = (entry for entry in target.objects.values() if entry.type.name == "AssetBundle")
    assets = asset_bundle.read_typetree()
    container, = (info for key, info in assets["m_Container"]
                  if key.endswith("/mdl_120_00_000p.prefab"))
    if container["preloadIndex"] + container["preloadSize"] != len(assets["m_PreloadTable"]):
        raise ValueError("Original model prefab no longer occupies the last preload segment")
    if old_wrapper:
        wrapper = target.objects[old_wrapper].read_typetree()
        first = wrapper["m_GameObject"]["m_PathID"]
        stop, = (i for i, ref in enumerate(assets["m_PreloadTable"]) if ref == pointer(first))
        removed = [ref["m_PathID"] for ref in assets["m_PreloadTable"][stop:]]
        if stop < container["preloadIndex"] or removed != list(range(first, first + len(removed))) or old_wrapper not in removed:
            raise ValueError("上次生成的模型对象清单不一致")
        for pid in removed:
            del target.objects[pid]
        del assets["m_PreloadTable"][stop:]
        container["preloadSize"] -= len(removed)
    assets["m_PreloadTable"].extend(pointer(pid) for pid in added)
    container["preloadSize"] += len(added)
    asset_bundle.save_typetree(assets)
    print(f"Appended {len(added)} model objects. Original event/player shell preserved.")


def serialize_bundle(bundle, scrambled):
    data = bundle.save(packer="lz4")
    if scrambled:
        data = bytes((value + SCRAMBLE_KEY[index % len(SCRAMBLE_KEY)]) % 256
                     for index, value in enumerate(data))
    return data, {"size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                  "delivery_crc32": f"{zlib.crc32(data):08X}"}


def verify_output(source_model, model_data, motion_data, required_motions):
    _, sf_model = load_bytes(model_data, "rebuilt model")
    _, sf_motion = load_bytes(motion_data, "rebuilt motion")
    anim = source_model.objects[EVENT_ANIMATION].read_typetree()
    before = {EVENT_ANIMATION, EVENT_REGISTRATION,
              *(item["m_PathID"] for item in anim["m_Animations"] if item["m_PathID"])}
    for pid in before:
        if sf_model.objects[pid].get_raw_data() != source_model.objects[pid].get_raw_data():
            raise ValueError(f"Original event registration or clip changed: {pid}")

    paths = set()
    transforms = set()
    skinned = []

    def visit(transform_id, path, parent_id):
        item = sf_model.objects[transform_id].read_typetree()
        if item["m_Father"]["m_PathID"] != parent_id or transform_id in transforms:
            raise ValueError(f"Inconsistent Transform tree at {path}")
        transforms.add(transform_id)
        paths.add(path)
        item_go = sf_model.objects[item["m_GameObject"]["m_PathID"]].read_typetree()
        for type_id, ref in item_go["m_Component"]:
            if type_id == 137:
                skinned.append(sf_model.objects[ref["m_PathID"]].read_typetree())
        for ref in item["m_Children"]:
            child_id = ref["m_PathID"]
            child = sf_model.objects[child_id].read_typetree()
            name = sf_model.objects[child["m_GameObject"]["m_PathID"]].peek_name()
            visit(child_id, f"{path}/{name}" if path else name, transform_id)

    visit(RIG_TRANSFORM, "", sf_model.objects[RIG_TRANSFORM].read_typetree()["m_Father"]["m_PathID"])
    if not skinned:
        raise ValueError("New model has no reachable skinned mesh")
    faces = 0
    for item in skinned:
        mesh = sf_model.objects[item["m_Mesh"]["m_PathID"]]
        m = mesh.read_typetree()
        bone_refs = {ref["m_PathID"] for ref in item["m_Bones"]}
        if not bone_refs or not bone_refs <= transforms:
            raise ValueError(f"Mesh {m['m_Name']} has bones outside the animation hierarchy")
        if len(m["m_BindPose"]) != len(item["m_Bones"]):
            raise ValueError(f"Mesh {m['m_Name']} has incomplete bind poses")
        if len(m["m_Skin"]) != m["m_VertexData"]["m_VertexCount"]:
            raise ValueError(f"Mesh {m['m_Name']} has incomplete bone weights")
        faces += sum(s["indexCount"] // 3 for s in m["m_SubMeshes"])
        for ref in item["m_Materials"]:
            if sf_model.objects[ref["m_PathID"]].type.name != "Material":
                raise ValueError(f"Mesh {m['m_Name']} has an invalid material reference")

    verified = set()
    for sf in (sf_model, sf_motion):
        for obj in sf.objects.values():
            if obj.type.name != "AnimationClip" or obj.peek_name() not in required_motions:
                continue
            data = obj.read_typetree()
            bindings = {channel["path"]
                        for group in ("m_RotationCurves", "m_EulerCurves", "m_PositionCurves", "m_ScaleCurves")
                        for channel in data[group]}
            if not bindings or not bindings <= paths or not data["m_Legacy"]:
                raise ValueError(f"Unbound motion {data['m_Name']}: {sorted(bindings - paths)[:6]}")
            verified.add(data["m_Name"])
    if verified != set(required_motions):
        raise ValueError("Some required motions disappeared after serializing")
    return {"event_registrations": len(anim["m_Animations"]), "event_objects_unchanged": len(before),
            "skinned_meshes": len(skinned), "skinned_triangles": faces, "bound_motions": len(verified)}


