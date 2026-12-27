"""docker-compose.yml extractor.

Each service in `services:` becomes a compose:service Resource. We harvest:
  * image / build dependencies (USES technology, DEPENDS_ON the Dockerfile)
  * depends_on, links, extends, volumes_from, network_mode: service edges
  * environment / env_file (env_var/env_ref entities, DEPENDS_ON the env file)
  * ports (port entities)
  * named volumes (compose:volume Resources, MOUNTS edges): deleting one deletes data
  * networks
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    as_dict,
    as_list,
    environment_from_name,
    environment_from_tags,
    image_edge,
    load_yaml_documents,
)


_KIND = "compose:service"
_INTERPOLATION_RE = re.compile(r"(?<!\$)\$(?:\{([A-Za-z_]\w*)|([A-Za-z_]\w*))")
_URL_HOST_RE = re.compile(r"(?:^|[/@,=\s])([A-Za-z0-9][\w-]*)(?::\d{2,5}\b|(?=/|$))")


class DockerComposeExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("docker-compose")
        doc = as_dict(next(iter(load_yaml_documents(content)), None))
        services = doc.get("services")
        if services is None and "version" not in doc:
            # Compose v1: services at the top level.
            services = {k: v for k, v in doc.items()
                        if isinstance(v, dict) and ("image" in v or "build" in v)}
        services = {str(k): v for k, v in as_dict(services).items() if isinstance(v, dict)}

        volumes = as_dict(doc.get("volumes"))
        for name, svc in services.items():
            self._emit_service(name, svc, path, set(services), volumes, result)

        for name, options in volumes.items():
            # The name Docker knows it by, when it is not <project>_<name>.
            real = str(as_dict(options).get("name") or name)
            env, source = environment_from_name(real)
            result.resources.append(ExtractedResource(
                name=str(name), kind="compose:volume", environment=env, environment_source=source,
                properties={"cloud_name": real} if real != name else {},
                context_snippet=f"named volume {name} in {path.name}",
            ))
        for name in as_dict(doc.get("networks")):
            result.entities.append(ExtractedEntity(
                name=str(name), entity_type="network",
                context_snippet="top-level network",
            ))
        for name in dict.fromkeys(a or b for a, b in _INTERPOLATION_RE.findall(content)):
            result.entities.append(ExtractedEntity(
                name=name, entity_type="env_ref",
                context_snippet=f"interpolated in {path.name}",
            ))
        return result

    def _emit_service(
        self, name: str, svc: dict, path: Path, services: set[str], volumes: dict,
        result: ExtractionResult,
    ) -> None:
        props: dict[str, Any] = {}

        def edge(target: Any, target_type: str = _KIND, /, *, scope: str = "compose",
                 rel: str = "DEPENDS_ON", file: str = "", **properties: Any) -> None:
            if isinstance(target, str) and target and (target, target_type) != (name, _KIND):
                result.edges.append(ExtractedEdge(
                    source_name=name, source_kind="resource", source_type=_KIND,
                    target_name=target, target_kind="resource", target_type=target_type,
                    target_namespace=file, rel_type=rel, scope=scope, properties=properties,
                ))

        image = svc.get("image")
        if isinstance(image, str):
            props["image"] = image
            if e := image_edge(name, _KIND, image):
                result.technologies.append(e.target_name)
                result.edges.append(e)
        if "build" in svc:
            build = svc["build"] if isinstance(svc["build"], dict) else {"context": svc["build"]}
            context = str(build.get("context") or ".")
            dockerfile = str(build.get("dockerfile") or "Dockerfile")
            props["build"] = {"context": context, "dockerfile": dockerfile}
            if "://" not in context:
                edge(f"{context}/{dockerfile}", "docker:image", scope="path", via="build")
        if profiles := as_list(svc.get("profiles")):
            props["profiles"] = [str(p) for p in profiles]

        labels: dict[Any, Any] = {}
        for found in (svc.get("labels"), as_dict(svc.get("deploy")).get("labels")):
            labels |= dict(str(item).partition("=")[::2] for item in found) \
                if isinstance(found, list) else as_dict(found)
        env, source = environment_from_tags(labels)
        if source != "tag":
            named = environment_from_name(name)
            env, source = named if named[0] else (env, source)
        result.resources.append(ExtractedResource(
            name=name, kind=_KIND, environment=env, environment_source=source,
            properties=props,
            context_snippet=f"compose service {name} in {path.name}",
        ))

        # depends_on is a list, or a map with conditions.
        depends = svc.get("depends_on")
        for dep in [depends] if isinstance(depends, str) else list(depends or []):
            edge(str(dep))
        for link in as_list(svc.get("links")):
            edge(str(link).split(":")[0], via="links")
        for other in as_list(svc.get("volumes_from")):
            edge(str(other).split(":")[0], via="volumes_from")
        for key in ("network_mode", "pid", "ipc"):
            if str(svc.get(key, "")).startswith("service:"):
                edge(str(svc[key]).removeprefix("service:"), via=key)
        extends = svc.get("extends")
        if isinstance(extends, str):
            edge(extends, via="extends")
        elif isinstance(extends, dict):
            edge(str(extends.get("service") or ""), file=str(extends.get("file") or ""), via="extends")

        env_files = svc.get("env_file") or []
        for item in [env_files] if isinstance(env_files, (str, dict)) else as_list(env_files):
            file = item.get("path") if isinstance(item, dict) else item
            edge(file, "env:file", scope="path", via="env_file")

        self._emit_environment(name, svc.get("environment"), services, edge, result)

        for port in as_list(svc.get("ports")):
            text = str(port.get("target", "")) if isinstance(port, dict) else str(port)
            # Container side: last field, without the protocol.
            container_side = text.split(":")[-1].split("/")[0]
            if container_side.isdigit():
                result.entities.append(ExtractedEntity(
                    name=container_side, entity_type="port", value=text,
                    context_snippet=f"service {name}",
                ))

        for volume in as_list(svc.get("volumes")):
            if isinstance(volume, dict):
                source_name, target = str(volume.get("source") or ""), str(volume.get("target") or "")
            else:
                source_name, _sep, target = str(volume).partition(":")
            # A path is a bind mount; only names are volumes with a life of their own.
            if source_name in volumes:
                edge(source_name, "compose:volume", rel="MOUNTS", scope="file", target=target)

    def _emit_environment(self, name: str, env: Any, services: set[str], edge: Any,
                          result: ExtractionResult) -> None:
        pairs: list[tuple[str, Any]] = []
        if isinstance(env, list):
            for item in env:
                key, sep, value = str(item).partition("=")
                pairs.append((key.strip(), value.strip() if sep else None))
        elif isinstance(env, dict):
            pairs = [(str(k), v) for k, v in env.items()]
        for key, raw in pairs:
            # No value means "take it from the shell", so it is a reference.
            value = "" if raw is None else str(raw).lower() if isinstance(raw, bool) else str(raw)
            result.entities.append(ExtractedEntity(
                name=key, entity_type="env_ref" if raw is None else "env_var",
                value=value, context_snippet=f"service {name}", owner=name,
            ))
            # postgres://db:5432/app is a dependency on the service `db`.
            for host in dict.fromkeys(_URL_HOST_RE.findall(value)):
                explicit = "://" in value or f"{host}:" in value or key.upper().endswith(
                    ("HOST", "ADDR", "ADDRESS", "URL", "URI", "SERVER", "ENDPOINT"))
                if host in services and host != name and explicit:
                    edge(host, via=key)
