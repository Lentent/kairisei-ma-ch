"""Build an Android Legacy rig from FBX geometry and PNG materials."""

from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import math
import struct
import zlib

from PIL import Image
import ufbx

from transplant import (
    MESH_TEMPLATE, OLD_SHADOW, RIG_TRANSFORM, ModelTransplant, pointer,
    register_model_dependencies,
)


FBX_OPTIONS = {
    "target_axes": ufbx.axes_left_handed_y_up,
    "target_unit_meters": 1.0,
    "space_conversion": ufbx.SpaceConversion.ADJUST_TRANSFORMS,
}

# Native wrappers keep borrowed references to the scene and sometimes to their parent wrapper.
_native_objects = []


def retain(value):
    _native_objects.append(value)
    return value


def collect(values):
    retain(values)
    return [retain(values[i]) for i in range(len(values))]


def read_scene(path):
    return retain(ufbx.load_file(str(path), **FBX_OPTIONS))


def vec3(values):
    return dict(zip("xyz", values))


def quat(values):
    return dict(zip("xyzw", values))


def aabb(positions):
    mins = [min(p[i] for p in positions) for i in range(3)]
    maxs = [max(p[i] for p in positions) for i in range(3)]
    return {"m_Center": vec3((lo + hi) / 2 for lo, hi in zip(mins, maxs)),
            "m_Extent": vec3((hi - lo) / 2 for lo, hi in zip(mins, maxs))}


def bind_pose(matrix):
    columns = [*matrix, (0.0, 0.0, 0.0)]
    columns[3] = tuple(matrix.c3)
    return {f"e{row}{column}": float(columns[column][row]) if row < 3 else float(column == 3)
            for row in range(4) for column in range(4)}


def weights_for(skin, vertex):
    vertices = retain(skin.vertices)
    weights = retain(skin.weights)
    record = vertices[vertex]
    influences = [(weights[i].cluster_index, weights[i].weight)
                  for i in range(record.weight_begin, record.weight_begin + record.num_weights)]
    influences = sorted(influences, key=lambda item: item[1], reverse=True)[:4]
    total = sum(value for _, value in influences)
    return tuple((bone, value / total) for bone, value in influences if value > 0) if total > 0 else ((0, 1.0),)


def encode_skin(weight_list, used_bone_numbers):
    numbering = {index: order for order, index in enumerate(used_bone_numbers)}
    result = []
    for row in weight_list:
        padded = [(numbering[bone], value) for bone, value in row] + [(0, 0.0)] * (4 - len(row))
        result.append({**{f"weight[{i}]": value for i, (_, value) in enumerate(padded)},
                       **{f"boneIndex[{i}]": bone for i, (bone, _) in enumerate(padded)}})
    return result


def triangle_corners(face):
    # This pack's faces range from triangles through pentagons. Keep the supplied winding.
    first = face.index_begin
    for point in range(1, face.num_indices - 1):
        yield first, first + point, first + point + 1


def material_path(root, name):
    if not name or any(character in name for character in "/\\:") or name in (".", ".."):
        raise ValueError(f"无效的材质名称：{name}")
    path = root / "textures" / f"{name}.png"
    if path.is_file():
        return path
    texture_name = "Eye" if name == "Eyes" else name
    alternate = root / "textures" / f"{texture_name}_Base.png"
    return alternate if alternate.is_file() else path


def mesh_buffers(mesh, mesh_template):
    positions = retain(mesh.vertex_position)
    normals = retain(mesh.vertex_normal)
    uvs = retain(mesh.vertex_uv)
    pos_values, pos_ids = retain(positions.values), retain(positions.indices)
    norm_values, norm_ids = retain(normals.values), retain(normals.indices)
    uv_values, uv_ids = retain(uvs.values), retain(uvs.indices)
    if not positions.exists or not normals.exists or not uvs.exists:
        raise ValueError(f"{mesh.name} is missing positions, normals, or UV")
    faces = retain(mesh.faces)
    materials = retain(mesh.face_material)
    deformers = collect(mesh.skin_deformers)
    if len(deformers) > 1:
        raise ValueError(f"{mesh.name} uses multiple skin deformers")
    skin = deformers[0] if deformers else None
    clusters = collect(skin.clusters) if skin is not None else []
    indices_by_material = defaultdict(list)
    vertices = []
    vertex_keys = {}
    control_points = []
    for k in range(len(faces)):
        face = faces[k]
        material_index = materials[k] if len(materials) else 0
        for triangle in triangle_corners(face):
            for corner in triangle:
                key = (pos_ids[corner], norm_ids[corner], uv_ids[corner])
                index = vertex_keys.get(key)
                if index is None:
                    index = len(vertices)
                    vertex_keys[key] = index
                    vertices.append((*pos_values[key[0]], *norm_values[key[1]], *uv_values[key[2]]))
                    control_points.append(key[0])
                indices_by_material[material_index].append(index)
    if not vertices or len(vertices) >= 65536:
        raise ValueError(f"{mesh.name} cannot use the client's 16-bit index format")
    vertex_data = b"".join(struct.pack("<8f", *row) for row in vertices)
    all_positions = [v[:3] for v in vertices]
    submeshes = []
    index_data = bytearray()
    for material in sorted(indices_by_material):
        packed = indices_by_material[material]
        first = min(packed)
        last = max(packed)
        submeshes.append({
            "firstByte": len(index_data),
            "indexCount": len(packed),
            "topology": 0,
            "firstVertex": first,
            "vertexCount": last - first + 1,
            "localAABB": aabb([all_positions[i] for i in set(packed)]),
        })
        index_data.extend(struct.pack(f"<{len(packed)}H", *packed))
    clone = deepcopy(mesh_template)
    clone.update(m_Name=mesh.name, m_SubMeshes=submeshes, m_IndexBuffer=list(index_data),
                 m_Skin=[], m_BindPose=[], m_BoneNameHashes=[], m_RootBoneNameHash=0,
                 m_MeshCompression=0, m_IsReadable=True, m_KeepVertices=True, m_KeepIndices=True,
                 m_LocalAABB=aabb(all_positions), m_BakedConvexCollisionMesh=[], m_BakedTriangleCollisionMesh=[])
    clone["m_Shapes"] = {key: [] for key in mesh_template["m_Shapes"]}
    channel = lambda offset, dimension: {"stream": 0, "offset": offset, "format": 0, "dimension": dimension}
    clone["m_VertexData"] = {"m_CurrentChannels": 11, "m_VertexCount": len(vertices),
                             "m_Channels": [channel(0, 3), channel(12, 3), channel(0, 0), channel(24, 2),
                                            channel(0, 0), channel(0, 0), channel(0, 0), channel(0, 0)],
                             "m_DataSize": vertex_data}
    used_clusters = []
    if skin is not None:
        by_control = {vertex: weights_for(skin, vertex) for vertex in set(control_points)}
        skin_rows = [by_control[vertex] for vertex in control_points]
        used = sorted({i for row in skin_rows for i, _ in row})
        used_clusters = [clusters[i] for i in used]
        clone["m_BindPose"] = [bind_pose(cluster.geometry_to_bone) for cluster in used_clusters]
        clone["m_BoneNameHashes"] = [zlib.crc32(retain(cluster.bone_node).name.encode("utf-8"))
                                      for cluster in used_clusters]
        clone["m_Skin"] = encode_skin(skin_rows, used)
    return clone, used_clusters, sorted(indices_by_material)


class FbxModelAssembler:
    def __init__(self, target, model_root, settings):
        self.bridge = ModelTransplant(target)
        self.target = target
        self.model_root = Path(model_root)
        self.settings = settings
        self.materials = {}
        self.images = {}
        self.nodes = {}
        self.transforms = {}
        self.geometry = []
        self.preview_meshes = []

    def create(self, kind, values):
        src = self.bridge.templates[kind].read_typetree()
        src.update(values)
        obj = self.bridge.allocate(kind)
        obj.save_typetree(src)
        return obj.path_id

    def material(self, name):
        if name in self.materials:
            return self.materials[name]
        path = material_path(self.model_root, name)
        if not path.is_file():
            raise ValueError(f"缺少材质贴图 textures/{name}.png")
        with Image.open(path) as source:
            if source.format != "PNG" or max(source.size) > 4096:
                raise ValueError(f"材质贴图须为最大 4096×4096 的 PNG：{name}")
            image = source.convert("RGBA").transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        data = image.tobytes()
        texture = self.create("Texture2D", {
            "m_Name": name, "m_Width": image.width, "m_Height": image.height,
            "m_CompleteImageSize": len(data), "m_TextureFormat": 4, "m_MipCount": 1,
            "m_ImageCount": 1, "m_TextureDimension": 2, "image data": data,
            "m_StreamData": {"offset": 0, "size": 0, "path": ""},
        })
        material = self.bridge.templates["Material"].read_typetree()
        for key, value in material["m_SavedProperties"]["m_TexEnvs"]:
            value["m_Texture"] = pointer(texture if key["name"] == "_MainTex" else 0)
        material["m_Name"] = name
        self.materials[name] = self.create("Material", material)
        self.images[name] = path
        return self.materials[name]

    def node_objects(self, name, parent, local):
        go = self.bridge.allocate("GameObject")
        transform = self.bridge.allocate("Transform")
        self.nodes[transform.path_id] = (go, transform, name, parent, local, [], [])
        if parent in self.nodes:
            self.nodes[parent][5].append(transform.path_id)
        return transform.path_id

    def add_fbx_nodes(self, scene, parent, weapon=False):
        raw_nodes = collect(scene.nodes)
        scene_nodes = {}
        for item in raw_nodes:
            if item.is_root:
                scene_nodes[item.element_id] = parent
                continue
            parent_id = scene_nodes[retain(item.parent).element_id]
            local = item.local_transform
            name = item.name
            if weapon and parent_id == parent:
                angle = math.radians(self.settings["weapon_roll"]) / 2
                local = (self.settings["weapon_offset"], (0.0, 0.0, math.sin(angle), math.cos(angle)), (1.0, 1.0, 1.0))
                name = "CustomWeapon_" + name
            node_id = self.node_objects(name, parent_id, local)
            scene_nodes[item.element_id] = node_id
            mesh = retain(item.mesh)
            if mesh is not None:
                if item.has_geometry_transform:
                    raise ValueError(f"FBX 节点 {item.name} 有独立几何变换，请在导出时烘焙")
                self.geometry.append((node_id, item, mesh, scene_nodes))
        if not weapon:
            for item in raw_nodes:
                if item.is_root:
                    continue
                if item.name in self.transforms:
                    raise ValueError(f"FBX 节点名称重复：{item.name}")
                self.transforms[item.name] = scene_nodes[item.element_id]

    def renderer_for(self, node_id, source_node, mesh, source_nodes):
        old_mesh = self.target.objects[MESH_TEMPLATE].read_typetree()
        geometry, clusters, used_materials = mesh_buffers(mesh, old_mesh)
        mesh_id = self.create("Mesh", geometry)
        materials = collect(source_node.materials)
        names = [materials[i].name for i in used_materials]
        pointers = [pointer(self.material(name)) for name in names]
        go_id = self.nodes[node_id][0].path_id
        components = self.nodes[node_id][6]
        bones = [source_nodes[retain(cluster.bone_node).element_id] for cluster in clusters]
        if bones:
            renderer = self.create("SkinnedMeshRenderer", {
                "m_GameObject": pointer(go_id), "m_Mesh": pointer(mesh_id), "m_Bones": [pointer(bone) for bone in bones],
                "m_Materials": pointers, "m_BlendShapeWeights": [], "m_Quality": 4, "m_UpdateWhenOffscreen": True,
                "m_RootBone": pointer(self.transforms[self.settings["skin_root"]]), "m_AABB": geometry["m_LocalAABB"],
                "m_StaticBatchRoot": pointer(0), "m_ProbeAnchor": pointer(0),
            })
            components.append((137, pointer(renderer)))
        else:
            renderer = self.create("MeshRenderer", {"m_GameObject": pointer(go_id), "m_Materials": pointers,
                                                     "m_StaticBatchRoot": pointer(0), "m_ProbeAnchor": pointer(0)})
            mesh_filter = self.create("MeshFilter", {"m_GameObject": pointer(go_id), "m_Mesh": pointer(mesh_id)})
            components.extend(((33, pointer(mesh_filter)), (23, pointer(renderer))))
        self.preview_meshes.append((node_id, geometry, bones, names))

    def wrapper_transform(self):
        yaw = math.radians(self.settings["yaw"]) / 2
        rotation = (0.0, math.sin(yaw), 0.0, math.cos(yaw))
        if self.settings["flip"]:
            # Preserve the Adventurer preset's original bind-pose correction.
            previous = self.target.objects[RIG_TRANSFORM].read_typetree()["m_LocalRotation"]
            x, y, z, w = (-previous["x"], -previous["y"], -previous["z"], previous["w"])
            a, b, c, d = (rotation[1], 0.0, rotation[3], 0.0)
            rotation = (w*a+x*d+y*c-z*b, w*b-x*c+y*d+z*a, w*c+x*b-y*a+z*d, w*d-x*a-y*b-z*c)
        scale = self.settings["scale"]
        return ((0.0, self.settings["height"], 0.0), rotation, (scale, scale, scale))

    def emit(self):
        wrapper = self.node_objects("CustomAppearance", RIG_TRANSFORM, self.wrapper_transform())
        self.add_fbx_nodes(read_scene(self.model_root / "model.fbx"), wrapper)
        if self.settings["skin_root"] not in self.transforms:
            raise ValueError("请选择有效的模型根骨骼")
        for name, bone in self.settings["anchors"].items():
            if bone not in self.transforms:
                raise ValueError(f"请选择 {name} 对应的骨骼")
        weapon = self.model_root / "weapon.fbx"
        if weapon.is_file():
            hand = self.transforms[self.settings["anchors"]["s_050"]]
            self.add_fbx_nodes(read_scene(weapon), hand, weapon=True)
        for name, bone in self.settings["anchors"].items():
            if name != bone:
                if name in self.transforms:
                    raise ValueError(f"模型已有 {name}，请直接将其选为挂点")
                self.node_objects(name, self.transforms[bone],
                                  ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 1.0, 1.0)))
        for geometry in self.geometry:
            self.renderer_for(*geometry)
        for pid, (go, transform, name, parent, local, children, components) in self.nodes.items():
            go_data = self.bridge.templates["GameObject"].read_typetree()
            go_data.update(m_Name=name, m_IsActive=True, m_Tag=0,
                           m_Component=[(4, pointer(pid)), *components])
            go.save_typetree(go_data)
            pos, rot, scale = local
            tf = self.bridge.templates["Transform"].read_typetree()
            tf.update(m_GameObject=pointer(go.path_id), m_Children=[pointer(k) for k in children],
                      m_Father=pointer(parent), m_LocalRotation=quat(rot),
                      m_LocalPosition=vec3(pos), m_LocalScale=vec3(scale))
            transform.save_typetree(tf)
        rig = self.target.objects[RIG_TRANSFORM]
        values = rig.read_typetree()
        old_wrapper = 0
        for child in values["m_Children"]:
            if child["m_PathID"] != OLD_SHADOW:
                reader = self.target.objects[child["m_PathID"]]
                removed = reader.read_typetree()
                owner = self.target.objects[removed["m_GameObject"]["m_PathID"]]
                if owner.peek_name() == "CustomAppearance":
                    old_wrapper = reader.path_id
                removed["m_Father"] = pointer(0)
                reader.save_typetree(removed)
        values["m_Children"] = [pointer(wrapper), pointer(OLD_SHADOW)]
        rig.save_typetree(values)
        register_model_dependencies(self.target, self.bridge.added, old_wrapper)
        return wrapper

