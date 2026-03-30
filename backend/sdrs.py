from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

try:
    from cachetools import TTLCache, cached
except ImportError:  # pragma: no cover - fallback when cachetools is unavailable
    from collections import OrderedDict
    from functools import wraps

    class TTLCache(dict):
        def __init__(self, maxsize: int, ttl: int):
            super().__init__()
            self.maxsize = maxsize
            self.ttl = ttl
            self._expires: OrderedDict[object, float] = OrderedDict()

        def _is_expired(self, key: object) -> bool:
            expires_at = self._expires.get(key)
            return expires_at is not None and expires_at < time.time()

        def _cleanup(self) -> None:
            expired = [key for key in list(self._expires.keys()) if self._is_expired(key)]
            for key in expired:
                super().pop(key, None)
                self._expires.pop(key, None)

        def __contains__(self, key: object) -> bool:  # type: ignore[override]
            if self._is_expired(key):
                super().pop(key, None)
                self._expires.pop(key, None)
                return False
            return super().__contains__(key)

        def __getitem__(self, key):  # type: ignore[override]
            if key in self:
                return super().__getitem__(key)
            raise KeyError(key)

        def __setitem__(self, key, value) -> None:  # type: ignore[override]
            self._cleanup()
            if key not in self and len(self) >= self.maxsize:
                oldest_key = next(iter(self._expires.keys()), None)
                if oldest_key is not None:
                    super().pop(oldest_key, None)
                    self._expires.pop(oldest_key, None)
            super().__setitem__(key, value)
            self._expires[key] = time.time() + self.ttl

        def get(self, key, default=None):  # type: ignore[override]
            return super().get(key, default) if key in self else default

        def pop(self, key, default=None):  # type: ignore[override]
            self._expires.pop(key, None)
            return super().pop(key, default)

        def clear(self) -> None:  # type: ignore[override]
            super().clear()
            self._expires.clear()

    def cached(cache: TTLCache):
        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                key = (args, tuple(sorted(kwargs.items())))
                if key in cache:
                    return cache[key]
                value = func(*args, **kwargs)
                cache[key] = value
                return value

            wrapper.cache = cache
            return wrapper

        return decorator

from .config import Settings
from .models import DatastoreCluster, DatastoreMember, HealthResponse, OperationResult, Recommendation
from .vcenter import VCenterClient, renew_session_on_not_authenticated

try:
    from pyVim.task import WaitForTask
    from pyVmomi import vim, vmodl
except ImportError:  # pragma: no cover - depends on runtime environment
    WaitForTask = None
    vim = None
    vmodl = None


logger = logging.getLogger("sdrs.operations")


def _bytes_to_gb(value: int | float | None) -> float | None:
    if value is None:
        return None
    return round(float(value) / (1024**3), 2)


def _safe_usage_pct(capacity_gb: float | None, free_gb: float | None) -> float | None:
    if capacity_gb is None or free_gb is None or capacity_gb <= 0:
        return None
    used_gb = max(capacity_gb - free_gb, 0)
    return round((used_gb / capacity_gb) * 100, 2)


def _stringify(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return str(value)
    except Exception:
        return None


class SDRSService:
    def __init__(self, settings: Settings, vcenter_client: VCenterClient) -> None:
        self.settings = settings
        self.vcenter_client = vcenter_client
        self.health_cache: TTLCache = TTLCache(maxsize=1, ttl=settings.cache_ttl_seconds)
        self.recommendation_cache: TTLCache = TTLCache(maxsize=128, ttl=settings.cache_ttl_seconds)
        self.recommendation_index: dict[str, Recommendation] = {}

    @cached(TTLCache(maxsize=32, ttl=60))
    @renew_session_on_not_authenticated
    def get_datastore_clusters(self) -> list[DatastoreCluster]:
        if vim is None or not self.settings.has_vcenter_credentials:
            return []

        content = self.vcenter_client.si.RetrieveContent()
        view = content.viewManager.CreateContainerView(content.rootFolder, [vim.StoragePod], True)

        try:
            pods = list(view.view)
            if not pods:
                return []

            pod_props = self._retrieve_properties(
                content,
                pods,
                vim.StoragePod,
                [
                    "name",
                    "childEntity",
                    "podStorageDrsEntry.storageDrsConfig.podConfig.enabled",
                    "podStorageDrsEntry.storageDrsConfig.podConfig.defaultVmBehavior",
                    "podStorageDrsEntry.recommendation",
                ],
            )

            datastore_mors: list[Any] = []
            for pod in pods:
                child_entities = pod_props.get(pod, {}).get("childEntity", []) or []
                for child in child_entities:
                    if self._is_datastore(child):
                        datastore_mors.append(child)

            datastore_props = self._retrieve_properties(
                content,
                datastore_mors,
                vim.Datastore,
                ["name", "summary.capacity", "summary.freeSpace"],
            )

            clusters: list[DatastoreCluster] = []
            for pod in pods:
                props = pod_props.get(pod, {})
                pod_id = getattr(pod, "_moId", None) or _stringify(getattr(pod, "name", None)) or ""
                name = _stringify(props.get("name")) or _stringify(getattr(pod, "name", None)) or pod_id

                enabled = bool(props.get("podStorageDrsEntry.storageDrsConfig.podConfig.enabled", False))
                default_behavior = _stringify(
                    props.get("podStorageDrsEntry.storageDrsConfig.podConfig.defaultVmBehavior")
                )
                sdrs_mode = self._resolve_sdrs_mode(enabled, default_behavior)

                raw_recs = props.get("podStorageDrsEntry.recommendation", []) or []
                pending_recommendations = len(raw_recs)

                datastores: list[DatastoreMember] = []
                total_capacity = 0.0
                total_free = 0.0

                child_entities = props.get("childEntity", []) or []
                for datastore_mor in child_entities:
                    if not self._is_datastore(datastore_mor):
                        continue

                    ds_prop = datastore_props.get(datastore_mor, {})
                    ds_name = _stringify(ds_prop.get("name")) or _stringify(
                        getattr(datastore_mor, "name", None)
                    )
                    capacity_gb = _bytes_to_gb(ds_prop.get("summary.capacity"))
                    free_gb = _bytes_to_gb(ds_prop.get("summary.freeSpace"))
                    usage_pct = _safe_usage_pct(capacity_gb, free_gb)

                    if capacity_gb is not None:
                        total_capacity += capacity_gb
                    if free_gb is not None:
                        total_free += free_gb

                    datastores.append(
                        DatastoreMember(
                            name=ds_name or "unknown",
                            capacity_gb=capacity_gb,
                            free_gb=free_gb,
                            usage_pct=usage_pct,
                        )
                    )

                clusters.append(
                    DatastoreCluster(
                        id=pod_id,
                        name=name,
                        sdrs_mode=sdrs_mode,
                        sdrs_enabled=sdrs_mode != "off",
                        datastores=sorted(datastores, key=lambda ds: ds.name.lower()),
                        pending_recommendations=pending_recommendations,
                        total_capacity_gb=round(total_capacity, 2) if total_capacity else None,
                        free_space_gb=round(total_free, 2) if total_free else None,
                        latency_ms=None,
                    )
                )

            return sorted(clusters, key=lambda item: item.name.lower())
        finally:
            view.Destroy()

    @renew_session_on_not_authenticated
    def get_recommendations(self, pod_key: str) -> list[Recommendation]:
        cached_recommendations = self.recommendation_cache.get(pod_key)
        if cached_recommendations is not None:
            return cached_recommendations

        if vim is None or not self.settings.has_vcenter_credentials:
            self.recommendation_cache[pod_key] = []
            return []

        content = self.vcenter_client.si.RetrieveContent()
        pod = self._find_storage_pod(content, pod_key)
        if pod is None:
            self.recommendation_cache[pod_key] = []
            return []

        pod_props = self._retrieve_properties(
            content,
            [pod],
            vim.StoragePod,
            ["podStorageDrsEntry.recommendation"],
        )
        raw_recommendations = pod_props.get(pod, {}).get("podStorageDrsEntry.recommendation", []) or []

        recommendations = [self._to_recommendation(raw, pod_key) for raw in raw_recommendations]

        self.recommendation_cache[pod_key] = recommendations
        for recommendation in recommendations:
            self.recommendation_index[recommendation.key] = recommendation

        return recommendations

    @renew_session_on_not_authenticated
    def apply_recommendation(
        self,
        key: str,
        requested_by: str = "system",
        confirm: bool = True,
    ) -> OperationResult:
        if not confirm:
            raise ValueError("Explicit confirmation is required before Storage vMotion.")

        if not self.settings.allow_recommendation_mutations:
            return self._log_operation(
                key=key,
                action="apply",
                status="blocked",
                requested_by=requested_by,
                message=(
                    "Mutation blocked. Set ALLOW_RECOMMENDATION_MUTATIONS=true to apply recommendations."
                ),
            )

        content = self.vcenter_client.si.RetrieveContent()
        srm = getattr(content, "storageResourceManager", None)
        if srm is None:
            raise RuntimeError("vCenter StorageResourceManager is unavailable.")

        try:
            task = self._apply_with_task(srm, key)
            task_result = self._wait_for_task(task)
            self._invalidate_caches()
            return self._log_operation(
                key=key,
                action="apply",
                status="success",
                requested_by=requested_by,
                message="Recommendation applied successfully.",
                task_result=_stringify(task_result),
            )
        except Exception as exc:
            if self._is_permission_error(exc):
                raise PermissionError(
                    "Permission denied while applying recommendation. "
                    "Ensure the service account has Storage DRS privileges."
                ) from exc
            raise

    @renew_session_on_not_authenticated
    def ignore_recommendation(
        self,
        key: str,
        requested_by: str = "system",
        reason: str | None = None,
    ) -> OperationResult:
        if not self.settings.allow_recommendation_mutations:
            return self._log_operation(
                key=key,
                action="ignore",
                status="blocked",
                requested_by=requested_by,
                message=(
                    "Mutation blocked. Set ALLOW_RECOMMENDATION_MUTATIONS=true to ignore recommendations."
                ),
            )

        content = self.vcenter_client.si.RetrieveContent()
        srm = getattr(content, "storageResourceManager", None)
        if srm is None:
            raise RuntimeError("vCenter StorageResourceManager is unavailable.")

        try:
            self._cancel_recommendation(srm, key)
            self._invalidate_caches()
            return self._log_operation(
                key=key,
                action="ignore",
                status="success",
                requested_by=requested_by,
                message=reason or "Recommendation ignored.",
            )
        except Exception as exc:
            if self._is_permission_error(exc):
                raise PermissionError(
                    "Permission denied while ignoring recommendation. "
                    "Ensure the service account has Storage DRS privileges."
                ) from exc
            raise

    @renew_session_on_not_authenticated
    def get_health(self) -> HealthResponse:
        cached_health = self.health_cache.get("health")
        if cached_health is not None:
            return cached_health

        clusters = self.get_datastore_clusters()

        total_capacity = sum(cluster.total_capacity_gb or 0.0 for cluster in clusters)
        total_free = sum(cluster.free_space_gb or 0.0 for cluster in clusters)
        used_space_percent = None
        if total_capacity > 0:
            used_space_percent = round(((total_capacity - total_free) / total_capacity) * 100, 2)

        health = HealthResponse(
            total_clusters=len(clusters),
            pending_recommendations=sum(cluster.pending_recommendations for cluster in clusters),
            avg_latency_ms=None,
            used_space_percent=used_space_percent,
            last_updated=datetime.now(timezone.utc),
        )

        self.health_cache["health"] = health
        return health

    def list_clusters(self) -> list[DatastoreCluster]:
        return self.get_datastore_clusters()

    def list_recommendations(self, cluster_id: str) -> list[Recommendation]:
        return self.get_recommendations(cluster_id)

    def _find_storage_pod(self, content: Any, pod_key: str) -> Any | None:
        if vim is None:
            return None

        view = content.viewManager.CreateContainerView(content.rootFolder, [vim.StoragePod], True)
        try:
            for pod in view.view:
                if getattr(pod, "_moId", None) == pod_key or getattr(pod, "name", None) == pod_key:
                    return pod
        finally:
            view.Destroy()
        return None

    def _retrieve_properties(
        self,
        content: Any,
        objects: list[Any],
        obj_type: Any,
        path_set: list[str],
    ) -> dict[Any, dict[str, Any]]:
        if not objects:
            return {}

        if vmodl is None:
            result: dict[Any, dict[str, Any]] = {}
            for obj in objects:
                obj_props: dict[str, Any] = {}
                for path in path_set:
                    obj_props[path] = self._get_nested_attr(obj, path)
                result[obj] = obj_props
            return result

        collector = content.propertyCollector
        property_spec = vmodl.query.PropertyCollector.PropertySpec(
            type=obj_type,
            all=False,
            pathSet=path_set,
        )
        object_specs = [
            vmodl.query.PropertyCollector.ObjectSpec(obj=obj, skip=False) for obj in objects
        ]
        filter_spec = vmodl.query.PropertyCollector.FilterSpec(
            objectSet=object_specs,
            propSet=[property_spec],
        )

        retrieved = collector.RetrievePropertiesEx(
            specSet=[filter_spec],
            options=vmodl.query.PropertyCollector.RetrieveOptions(maxObjects=500),
        )

        output: dict[Any, dict[str, Any]] = {}
        while retrieved is not None:
            for object_content in retrieved.objects:
                props: dict[str, Any] = {}
                for dynamic_property in object_content.propSet:
                    props[dynamic_property.name] = dynamic_property.val
                output[object_content.obj] = props

            token = getattr(retrieved, "token", None)
            if not token:
                break
            retrieved = collector.ContinueRetrievePropertiesEx(token)

        return output

    def _to_recommendation(self, raw: Any, pod_key: str) -> Recommendation:
        vm_name, source_ds, target_ds, migration_size_gb = self._extract_action_details(raw)

        reason_raw = _stringify(getattr(raw, "reason", None)) or _stringify(
            getattr(raw, "reasonText", None)
        )
        reason_type = self._classify_reason(reason_raw)

        priority = self._classify_priority(getattr(raw, "rating", None), reason_type)

        key = _stringify(getattr(raw, "key", None)) or ""
        return Recommendation(
            key=key,
            cluster_id=pod_key,
            vm_name=vm_name,
            source_datastore=source_ds,
            target_datastore=target_ds,
            reason=reason_raw,
            reason_type=reason_type,
            priority=priority,
            migration_size_gb=migration_size_gb,
            created_at=datetime.now(timezone.utc),
        )

    def _extract_action_details(self, raw: Any) -> tuple[str | None, str | None, str | None, float | None]:
        vm_name = None
        source_ds = None
        target_ds = None
        migration_size_gb = None

        actions = getattr(raw, "action", None) or []
        for action in actions:
            if vm_name is None:
                vm_name = _stringify(getattr(getattr(action, "vm", None), "name", None)) or _stringify(
                    getattr(getattr(action, "entity", None), "name", None)
                )

            if source_ds is None:
                source_ds = _stringify(
                    getattr(getattr(action, "source", None), "name", None)
                ) or _stringify(getattr(getattr(action, "srcDatastore", None), "name", None))

            if target_ds is None:
                target_ds = _stringify(
                    getattr(getattr(action, "destination", None), "name", None)
                ) or _stringify(getattr(getattr(action, "dstDatastore", None), "name", None))

            if migration_size_gb is None:
                migration_size_gb = _bytes_to_gb(
                    getattr(action, "size", None)
                    or getattr(action, "spaceRequirement", None)
                    or getattr(action, "spaceUtil", None)
                )

        if migration_size_gb is None:
            migration_size_gb = _bytes_to_gb(getattr(raw, "size", None))

        return vm_name, source_ds, target_ds, migration_size_gb

    @staticmethod
    def _classify_reason(reason_raw: str | None) -> str:
        if not reason_raw:
            return "other"

        value = reason_raw.lower()
        if "io" in value or "latency" in value:
            return "io"
        if "space" in value or "capacity" in value or "balance" in value:
            return "space"
        return "other"

    @staticmethod
    def _classify_priority(rating: Any, reason_type: str) -> str:
        try:
            rating_int = int(rating)
        except (TypeError, ValueError):
            rating_int = None

        if rating_int is not None:
            if rating_int >= 4:
                return "alta"
            if rating_int >= 2:
                return "media"
            return "baixa"

        if reason_type == "io":
            return "alta"
        if reason_type == "space":
            return "media"
        return "baixa"

    @staticmethod
    def _resolve_sdrs_mode(enabled: bool, default_behavior: str | None) -> str:
        if not enabled:
            return "off"

        behavior = (default_behavior or "").lower()
        if "auto" in behavior:
            return "automatico"
        return "manual"

    @staticmethod
    def _is_datastore(mor: Any) -> bool:
        wsdl_name = _stringify(getattr(mor, "_wsdlName", None)) or ""
        return wsdl_name.lower() == "datastore"

    @staticmethod
    def _get_nested_attr(obj: Any, dotted_path: str) -> Any:
        current = obj
        for part in dotted_path.split("."):
            if current is None or not hasattr(current, part):
                return None
            current = getattr(current, part)
        return current

    def _apply_with_task(self, srm: Any, key: str):
        if hasattr(srm, "ApplyStorageDrsRecommendation_Task"):
            try:
                return srm.ApplyStorageDrsRecommendation_Task(key=[key])
            except TypeError:
                return srm.ApplyStorageDrsRecommendation_Task([key])

        raise RuntimeError("ApplyStorageDrsRecommendation_Task is unavailable in this vCenter.")

    def _wait_for_task(self, task: Any) -> Any:
        if task is None:
            return None

        if WaitForTask is not None:
            WaitForTask(task)
            return getattr(getattr(task, "info", None), "result", None)

        while True:
            state = _stringify(getattr(getattr(task, "info", None), "state", None)) or ""
            state_lower = state.lower()
            if "success" in state_lower:
                return getattr(getattr(task, "info", None), "result", None)
            if "error" in state_lower:
                error = getattr(getattr(task, "info", None), "error", None)
                raise RuntimeError(_stringify(error) or "Task failed")
            time.sleep(1)

    def _cancel_recommendation(self, srm: Any, key: str) -> None:
        if hasattr(srm, "CancelStorageDrsRecommendation"):
            try:
                srm.CancelStorageDrsRecommendation(key=[key])
                return
            except TypeError:
                srm.CancelStorageDrsRecommendation([key])
                return

        if hasattr(srm, "CancelStorageDrsRecommendation_Task"):
            try:
                task = srm.CancelStorageDrsRecommendation_Task(key=[key])
            except TypeError:
                task = srm.CancelStorageDrsRecommendation_Task([key])
            self._wait_for_task(task)
            return

        raise RuntimeError("CancelStorageDrsRecommendation is unavailable in this vCenter.")

    def _invalidate_caches(self) -> None:
        clusters_cache = getattr(type(self).get_datastore_clusters, "cache", None)
        if clusters_cache is not None:
            clusters_cache.clear()

        self.recommendation_cache.clear()
        self.recommendation_index.clear()
        self.health_cache.pop("health", None)

    @staticmethod
    def _is_permission_error(exc: Exception) -> bool:
        exc_name = exc.__class__.__name__
        if exc_name in {"NoPermission", "PermissionDenied", "NoPrivilege"}:
            return True

        if vim is not None and hasattr(vim, "fault") and hasattr(vim.fault, "NoPermission"):
            if isinstance(exc, vim.fault.NoPermission):
                return True

        return False

    def _log_operation(
        self,
        key: str,
        action: str,
        status: str,
        requested_by: str,
        message: str,
        task_result: str | None = None,
    ) -> OperationResult:
        timestamp = datetime.now(timezone.utc)
        logger.info(
            "action=%s key=%s status=%s requested_by=%s timestamp=%s message=%s",
            action,
            key,
            status,
            requested_by,
            timestamp.isoformat(),
            message,
        )
        return OperationResult(
            key=key,
            action=action,
            status=status,
            message=message,
            requested_by=requested_by,
            task_result=task_result,
            timestamp=timestamp,
        )
