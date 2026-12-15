"""官方来源注册表加载器。

注册表放在 `config/cloud_sources.yaml`，加载后是不可变 dataclass。
这样 `allowed_domains` 在进程内只有一个来源——安全模块、抓取器、适配器
都从同一份里取，不会出现「安全模块拦得住但适配器绕过去」的缝。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import advisor_config


@dataclass(frozen=True)
class Route:
    kind: str  # product / pricing_doc / billing_doc / faq / purchase / purchase_doc
    url: str
    login_expected: bool = False

    @property
    def is_price_source(self) -> bool:
        return self.kind in {"pricing_doc", "billing_doc", "product"}


@dataclass(frozen=True)
class ProductSpec:
    provider: str
    product_id: str
    display_name: str
    family: str  # cloud_vm / lightweight
    # 产品定位：individual（个人/低负载建站）/ business（企业常规）/ enterprise（企业生产高可用）。
    # 这不是官网标价，是"工程判断"，用来在企业场景里提示轻量产品的适用边界。
    positioning: str = "business"
    # 产品级购买入口。必须有：轻量服务器和云主机的购买页不是一个 URL，
    # 用厂商级入口会导致用户点"购买"进错产品线。
    purchase_entry: str = ""
    routes: tuple[Route, ...] = ()

    def routes_of(self, *kinds: str) -> tuple[Route, ...]:
        return tuple(route for route in self.routes if route.kind in kinds)


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    display_name: str
    allowed_domains: tuple[str, ...]
    purchase_entry: str
    enabled: bool
    products: dict[str, ProductSpec] = field(default_factory=dict)

    def product(self, product_id: str) -> ProductSpec | None:
        return self.products.get(product_id)


@dataclass(frozen=True)
class Registry:
    providers: dict[str, ProviderSpec]

    def provider(self, provider_id: str) -> ProviderSpec | None:
        return self.providers.get(provider_id)

    def enabled_providers(self) -> list[ProviderSpec]:
        return [spec for spec in self.providers.values() if spec.enabled]

    def all_domains(self) -> tuple[str, ...]:
        domains: list[str] = []
        for spec in self.providers.values():
            domains.extend(spec.allowed_domains)
        return tuple(dict.fromkeys(domains))


def _product_purchase_entry(product_node: dict, routes: tuple[Route, ...]) -> str:
    """产品级购买入口的取值顺序：

    1. 产品节点显式写的 `purchase_entry`；
    2. 该产品下 `kind: purchase` 的路由（`login_expected: true` 也算，
       因为"购买页要登录"恰恰说明它就是购买页）；
    3. 都没有就留空，由厂商级入口兜底。

    不做"按命名规则拼 URL"：`xxx-buy.aliyun.com` 这种拼法实测过，会拼出
    一个连不上的域名。宁可留空让上层回退，也不要生成一个打不开的链接。
    """
    explicit = str((product_node or {}).get("purchase_entry") or "").strip()
    if explicit:
        return explicit
    for route in routes:
        if route.kind == "purchase" and route.url:
            return route.url
    return ""


def load_registry(path: Path | None = None) -> Registry:
    path = path or advisor_config.registry_path
    if not path.exists():
        raise FileNotFoundError(f"找不到官方来源注册表：{path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    providers: dict[str, ProviderSpec] = {}

    for provider_id, node in (raw.get("providers") or {}).items():
        node = node or {}
        products: dict[str, ProductSpec] = {}
        for product_id, product_node in (node.get("products") or {}).items():
            product_node = product_node or {}
            routes = tuple(
                Route(
                    kind=str(route.get("kind") or "").strip(),
                    url=str(route.get("url") or "").strip(),
                    login_expected=bool(route.get("login_expected", False)),
                )
                for route in (product_node.get("routes") or [])
                if (route or {}).get("url")
            )
            products[product_id] = ProductSpec(
                provider=provider_id,
                product_id=product_id,
                display_name=str(product_node.get("display_name") or product_id),
                family=str(product_node.get("family") or "cloud_vm"),
                positioning=str(product_node.get("positioning") or "business").lower(),
                purchase_entry=_product_purchase_entry(product_node, routes),
                routes=routes,
            )
        providers[provider_id] = ProviderSpec(
            provider_id=provider_id,
            display_name=str(node.get("display_name") or provider_id),
            allowed_domains=tuple(node.get("allowed_domains") or ()),
            purchase_entry=str(node.get("purchase_entry") or ""),
            # 没写 enabled 的默认启用；显式 enabled:false 的是第二阶段占位
            enabled=bool(node.get("enabled", True)),
            products=products,
        )

    return Registry(providers=providers)


registry = load_registry()


def resolve_providers(requested: list[str] | None) -> list[ProviderSpec]:
    """把用户/请求里的 provider 列表收敛成实际要跑的官方来源。

    不认识的 id 直接丢弃并交由编排器记进 trace——静默假装跑过是最坏的行为。
    """
    if not requested:
        return [spec for spec in registry.enabled_providers() if spec.products]
    resolved: list[ProviderSpec] = []
    for provider_id in requested:
        spec = registry.provider(provider_id)
        if spec is not None and spec.products:
            resolved.append(spec)
    return resolved


__all__ = [
    "ProductSpec",
    "ProviderSpec",
    "Registry",
    "Route",
    "load_registry",
    "registry",
    "resolve_providers",
]
