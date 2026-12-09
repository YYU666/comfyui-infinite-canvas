"""Validate and translate ComfyUI frontend graphs into the existing API import path."""
from __future__ import annotations

import math
import re

from workflow_extensions import comfy_input_fields, identifier, require

WORKFLOW_SCHEMA = "urn:comfyorg:schema:workflow:v1"
FRONTEND_ONLY = frozenset({"Note", "MarkdownNote", "Reroute", "PrimitiveNode"})
MODEL_SUFFIXES = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf")
MODEL_INPUTS = frozenset({"ckpt_name", "checkpoint", "checkpoint_name", "lora_name", "vae_name", "unet_name",
                          "diffusion_model", "clip_name", "clip_name1", "clip_name2", "clip_name3", "clip_name4",
                          "control_net_name", "upscale_model", "bg_removal_name", "style_model_name", "text_encoder",
                          "gligen_name", "model_path"})
MODEL_LOADER_FIELDS = {("UpscaleModelLoader", "model_name"), ("MinimaxH3LatentUpscaler3D", "model_name")}


def is_ui_workflow(value):
    return isinstance(value, dict) and (isinstance(value.get("nodes"), list) or {"nodes", "version"} <= value.keys())


def is_model_widget(class_type, field, spec=None, metadata=None):
    config = spec[1] if isinstance(spec, (list, tuple)) and len(spec) > 1 and isinstance(spec[1], dict) else {}
    metadata = metadata or {}
    if config.get("upload") or any(config.get(key) for key in ("image_upload", "video_upload", "audio_upload")):
        return False
    category = next((value for value in (metadata.get("model_type"), metadata.get("folder"), config.get("folder_type")) if isinstance(value, str)), "")
    widget_type = metadata.get("type")
    if (field in MODEL_INPUTS or field.startswith("lora_name_") or (class_type, field) in MODEL_LOADER_FIELDS
            or category in {"model", "models", "checkpoints", "loras", "text_encoders", "diffusion_models", "vae", "background_removal"}
            or isinstance(widget_type, str) and widget_type.lower() in {"model", "model_file", "checkpoint"}):
        return True
    # Only an explicitly model-named loader combo with exclusively weight choices
    # may fall back to file extensions. A text value alone establishes nothing.
    choices = spec[0] if spec and isinstance(spec[0], list) else None
    return (field in {"model", "model_name", "weight"} and "loader" in class_type.lower() and bool(choices)
            and all(isinstance(choice, str) and choice.lower().endswith(MODEL_SUFFIXES) for choice in choices))


def model_widget_value(class_type, field, value, spec, metadata=None):
    if not isinstance(value, str) or not is_model_widget(class_type, field, spec, metadata):
        return value
    choices = spec[0] if spec and isinstance(spec[0], list) else []
    if value in choices or value.lower().endswith(MODEL_SUFFIXES):
        return value
    raw = value.replace("\\", "/")
    matches = []
    for choice in choices:
        if not isinstance(choice, str) or not choice.lower().endswith(MODEL_SUFFIXES):
            continue
        stem = choice.replace("\\", "/").rsplit(".", 1)[0]
        if raw == stem or "/" not in raw and raw == stem.rsplit("/", 1)[-1]:
            matches.append(choice)
    return matches[0] if len(matches) == 1 else value


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _node_id(value):
    return type(value) is int and abs(value) < 2**53 or identifier(value)


def _vector(value):
    if isinstance(value, dict):
        value = [value.get("0"), value.get("1")]
    return isinstance(value, list) and len(value) == 2 and all(_number(item) for item in value)


def _slot(value):
    # Comfy frontend normalizes slot strings with parseInt rather than Number.
    if isinstance(value, str):
        match = re.match(r"^[\u0009-\u000d \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*([+-]?(?:0[xX][0-9a-fA-F]+|0(?![xX])|[1-9][0-9]*))", value)
        require(match is not None, "ComfyUI 工作流连接的端口编号无效。", "WORKFLOW_UI_INVALID")
        value = int(match[1], 16 if "x" in match[1].lower() else 10)
    require(type(value) is int and 0 <= value < 2**53, "ComfyUI 工作流连接的端口编号无效。", "WORKFLOW_UI_INVALID")
    return value


def _links(graph):
    return graph.get("links") or []


def _link_parts(link, v1):
    if v1:
        keys = ("id", "origin_id", "origin_slot", "target_id", "target_slot", "type")
        require(isinstance(link, dict) and set(keys) <= link.keys(), "ComfyUI v1 连接必须是具名对象。", "WORKFLOW_UI_INVALID")
        link = [link[key] for key in keys]
    else:
        require(isinstance(link, list) and len(link) == 6, "ComfyUI 0.4 连接必须是六项数组。", "WORKFLOW_UI_INVALID")
    identity, origin, origin_slot, target, target_slot, kind = link
    require(type(identity) is int and abs(identity) < 2**53 and _node_id(origin) and _node_id(target)
            and (isinstance(kind, str) or _number(kind) or isinstance(kind, list) and all(isinstance(item, str) for item in kind)),
            "ComfyUI 工作流连接定义无效。", "WORKFLOW_UI_INVALID")
    return identity, str(origin), _slot(origin_slot), str(target), _slot(target_slot)


def validate_ui_workflow(document):
    """Apply the versioned structural import rules and check link identities."""
    definitions = {}
    count = 0

    def validate(graph, depth=0):
        nonlocal count
        require(depth <= 20 and isinstance(graph, dict) and _number(graph.get("version")), "ComfyUI 工作流 version 必须是数字。", "WORKFLOW_UI_INVALID")
        v1 = graph["version"] == 1
        if v1:
            state = graph.get("state")
            require(isinstance(state, dict) and all(_number(state.get(key)) for key in ("lastGroupId", "lastNodeId", "lastLinkId", "lastRerouteId")),
                    f"ComfyUI v1 缺少有效 state（{WORKFLOW_SCHEMA}）。", "WORKFLOW_UI_INVALID")
        else:
            require(_node_id(graph.get("last_node_id")) and _number(graph.get("last_link_id")) and "links" in graph,
                    "ComfyUI 0.4 缺少 last_node_id、last_link_id 或 links。", "WORKFLOW_UI_INVALID")
        count += len(graph["nodes"]) if isinstance(graph.get("nodes"), list) else 0
        require(count <= 2000 and isinstance(graph.get("nodes"), list) and isinstance(graph.get("links", []), list),
                "ComfyUI 工作流节点或连接集合无效。", "WORKFLOW_UI_INVALID")
        by_id = {}
        for node in graph["nodes"]:
            require(isinstance(node, dict) and _node_id(node.get("id")) and identifier(node.get("type"))
                    and str(node["id"]) not in by_id and isinstance(node.get("properties", {}), dict)
                    and _vector(node.get("pos")) and _vector(node.get("size")) and isinstance(node.get("flags"), dict)
                    and _number(node.get("order")) and _number(node.get("mode"))
                    and isinstance(node.get("widgets_values", []), (list, dict)), "ComfyUI 界面节点定义无效。", "WORKFLOW_UI_INVALID")
            for direction in ("inputs", "outputs"):
                ports = node.get(direction, [])
                require(isinstance(ports, list) and all(isinstance(port, dict) and isinstance(port.get("name"), str) for port in ports),
                        "ComfyUI 工作流端口格式无效。", "WORKFLOW_UI_INVALID")
            by_id[str(node["id"])] = node
        io = {}
        for side in ("inputNode", "outputNode"):
            if side in graph:
                entry = graph[side]
                require(isinstance(entry, dict) and _node_id(entry.get("id")) and str(entry["id"]) not in by_id
                        and str(entry["id"]) not in io, "ComfyUI 子图端口节点无效。", "WORKFLOW_UI_INVALID")
                io[str(entry["id"])] = side
        seen = set()
        for link in _links(graph):
            link_id, origin, origin_slot, target, target_slot = _link_parts(link, v1)
            require(link_id not in seen and (origin in by_id or io.get(origin) == "inputNode")
                    and (target in by_id or io.get(target) == "outputNode"), "ComfyUI 工作流连接重复或引用不存在的节点。", "WORKFLOW_UI_INVALID")
            require(origin_slot < len(by_id[origin].get("outputs", [])) if origin in by_id else origin_slot < len(graph.get("inputs", [])),
                    "ComfyUI 工作流连接引用不存在的输出。", "WORKFLOW_UI_INVALID")
            require(target_slot < len(by_id[target].get("inputs", [])) if target in by_id else target_slot < len(graph.get("outputs", [])),
                    "ComfyUI 工作流连接引用不存在的输入。", "WORKFLOW_UI_INVALID")
            seen.add(link_id)
        container = graph.get("definitions", {})
        require(isinstance(container, dict) and isinstance(container.get("subgraphs", []), list), "ComfyUI 子图定义无效。", "WORKFLOW_UI_INVALID")
        for child in container.get("subgraphs", []):
            require(isinstance(child, dict) and identifier(child.get("id")) and child["id"] not in definitions
                    and child.get("version") == 1 and {"inputNode", "outputNode"} <= child.keys()
                    and all(isinstance(child.get(field, []), list) and all(isinstance(item, dict) and isinstance(item.get("name"), str) for item in child.get(field, []))
                            for field in ("inputs", "outputs", "widgets")), "ComfyUI 子图定义无效或重复。", "WORKFLOW_UI_INVALID")
            definitions[child["id"]] = child
            validate(child, depth + 1)

    validate(document)
    return definitions


def _input_widgets(node, definition, linked_slots):
    widgets = node.get("widgets_values", [])

    def widget_specs(fields, order):
        for section in ("required", "optional"):
            specs = fields.get(section, {})
            for field in order.get(section, specs):
                spec = specs.get(field, [])
                config = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
                if spec and not config.get("forceInput") and (isinstance(spec[0], list) or spec[0] in {"COMBO", "INT", "FLOAT", "BOOLEAN", "STRING", "COLOR", "COMFY_DYNAMICCOMBO_V3"}):
                    yield field, config, spec[0]

    specs = list(widget_specs(definition.get("input", {}), definition.get("input_order", {})))
    if isinstance(widgets, dict) and type(widgets.get("length")) is not int:
        names = {field for field, _, _ in specs}
        prefixes = tuple(name + "." for name in names)
        return {field: value for field, value in widgets.items() if field in names or field.startswith(prefixes)}
    if isinstance(widgets, dict):
        require(0 <= widgets["length"] <= 10000, "ComfyUI widget 值数量无效。", "WORKFLOW_UI_INVALID")
        widgets = [widgets.get(str(index)) for index in range(widgets["length"])]
    values = {}
    index = 0
    def read_widgets(specs, prefix=""):
        nonlocal index
        for field, config, kind in specs:
            if index >= len(widgets):
                return
            name = prefix + field
            value = values[name] = widgets[index]
            index += 1
            if config.get("control_after_generate") and index < len(widgets) and widgets[index] in ("fixed", "increment", "decrement", "randomize"):
                index += 1
            if (not prefix and name not in linked_slots and node["type"] in {"LoadImage", "LoadAudio", "LoadVideo"}
                    and index < len(widgets) and widgets[index] in ("image", "audio", "video", "choose file to upload")):
                index += 1
            if kind == "COMFY_DYNAMICCOMBO_V3":
                branch = next((option.get("inputs") for option in config.get("options", [])
                               if isinstance(option, dict) and option.get("key") == value), None)
                if isinstance(branch, dict):
                    read_widgets(widget_specs(branch, {}), name + ".")

    read_widgets(specs)
    return values


def convert_ui_workflow(document, definitions, object_info):
    require(isinstance(object_info, dict) and object_info, "导入 ComfyUI 界面工作流需要读取当前 ComfyUI 节点定义。", "COMFY_UNAVAILABLE")
    workflow = {}

    def expand(graph, prefix="", incoming=None, parents=()):
        array = graph["nodes"]
        nodes = {str(node["id"]): node for node in array}
        inbound = {}
        for link in _links(graph):
            _, origin, out_slot, target, in_slot = _link_parts(link, graph["version"] == 1)
            require((target, in_slot) not in inbound, "ComfyUI 工作流输入只能有一条连接。", "WORKFLOW_UI_INVALID")
            inbound[target, in_slot] = origin, out_slot
        input_id = str(graph.get("inputNode", {}).get("id"))
        output_id = str(graph.get("outputNode", {}).get("id"))
        cache = {}
        active = set()

        def source(node_id, slot):
            if node_id == input_id:
                return (incoming or {}).get(slot)
            node = nodes[node_id]
            cls = node["type"]
            if cls in {"Reroute", "PrimitiveNode"} or cls in definitions or node.get("mode") == 4:
                require(node_id not in active and len(active) < 100, "ComfyUI 工作流存在循环或过长的中转连接。", "WORKFLOW_UI_INVALID")
                active.add(node_id)
                try:
                    if cls in definitions:
                        return instance(node_id).get(slot)
                    if cls == "PrimitiveNode":
                        widgets = node.get("widgets_values", [])
                        name = node.get("outputs", [{}])[0].get("name")
                        return widgets.get(name) if isinstance(widgets, dict) else widgets[0] if widgets else None
                    # Legacy reroutes have one input. For bypassed backend nodes,
                    # follow the first connected input of the requested output type.
                    kind = node["outputs"][slot].get("type")
                    for index, port in enumerate(node.get("inputs", [])):
                        if (node_id, index) in inbound and (cls == "Reroute" or port.get("type") == kind):
                            return source(*inbound[node_id, index])
                    return None
                finally:
                    active.remove(node_id)
            if cls in FRONTEND_ONLY or node.get("mode") == 2:
                return None
            return [f"{prefix}{node_id}", slot]

        def instance(node_id):
            if node_id in cache:
                return cache[node_id]
            host = nodes[node_id]
            child = definitions[host["type"]]
            require(child["id"] not in parents and len(parents) < 20, "ComfyUI 子图递归调用。", "WORKFLOW_UI_INVALID")
            host_values = host.get("widgets_values", [])
            ports = child.get("inputs", [])
            host_slots = {port["name"]: index for index, port in enumerate(host.get("inputs", []))}
            supplied = {}
            for index, port in enumerate(ports):
                name = port["name"]
                edge = inbound.get((node_id, host_slots.get(name)))
                if edge:
                    supplied[index] = source(*edge)
                elif isinstance(host_values, dict) and name in host_values:
                    supplied[index] = host_values[name]
            widget_slots = [(index, port["name"]) for index, port in enumerate(ports)
                            if port.get("widget") or port.get("type") in ("COMBO", "STRING", "INT", "FLOAT", "BOOLEAN")]
            if isinstance(host_values, list):
                for (slot, _), value in zip(widget_slots, host_values):
                    if value is not None and supplied.get(slot) is None:
                        supplied[slot] = value
            cache[node_id] = expand(child, f"{prefix}{node_id}__", supplied, (*parents, child["id"]))
            return cache[node_id]

        for node_id, node in nodes.items():
            cls = node["type"]
            if node.get("mode") in (2, 4) or cls in FRONTEND_ONLY:
                continue
            if cls in definitions:
                source(node_id, 0)
                continue
            if (cls == "ImageCompare" and not node.get("outputs")
                    and any(item["type"] == "GeminiNanoBanana3" for item in nodes.values())):
                # The Nano Banana 3 edit template compares the saved image in a ComfyUI-only widget.
                continue
            require(len(workflow) < 2000, "展开后的 ComfyUI 工作流节点过多。", "WORKFLOW_UI_INVALID")
            require(cls in object_info, f"ComfyUI 缺少节点：{cls}", "COMFY_NODES_MISSING")
            ports = node.get("inputs", [])
            linked = {port["name"]: source(*inbound[node_id, index]) for index, port in enumerate(ports) if (node_id, index) in inbound}
            values = _input_widgets(node, object_info[cls], linked)
            values.update({name: value for name, value in linked.items() if value is not None})
            required, optional = comfy_input_fields(object_info[cls], values)
            metadata = {port["name"]: port.get("widget") for port in ports if isinstance(port.get("widget"), dict)}
            inputs = {field: model_widget_value(cls, field, values[field], spec, metadata.get(field))
                      for field, spec in {**required, **optional}.items() if field in values and values[field] is not None}
            for field, spec in required.items():
                if field in inputs or len(spec) < 2 or not isinstance(spec[1], dict):
                    continue
                default = spec[1].get("default")
                if default is not None:
                    inputs[field] = default
            expanded_id = f"{prefix}{node_id}"
            require(expanded_id not in workflow, "展开后的 ComfyUI 工作流节点身份重复。", "WORKFLOW_UI_INVALID")
            workflow[expanded_id] = {"class_type": cls, "inputs": inputs, "_meta": {"title": node.get("title") or cls}}
        return {slot: source(*edge) for (target, slot), edge in inbound.items() if target == output_id}

    expand(document)
    return workflow
