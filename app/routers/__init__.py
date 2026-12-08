"""Domain routers split from app/main.py."""
from importlib import import_module

_ORDER = [
    "board_consult",
    "excel_export",
    "billing_contracts",
    "auditor_ops",
    "adm_forms_settings",
    "governance_sign",
    "compliance_analytics",
    "dynamic_menu",
]


def register_domain_routers(app):
    """Import domain modules sequentially, share exports, and mount APIRoutes."""
    modules = []
    for name in _ORDER:
        mod = import_module(f".{name}", package=__name__)
        mod._export_to_main()
        modules.append(mod)
    for mod in modules:
        mod._sync_from_main()
    for mod in modules:
        for r in mod.router.routes:
            app.router.add_api_route(
                r.path,
                r.endpoint,
                response_model=r.response_model,
                status_code=r.status_code,
                tags=r.tags,
                dependencies=r.dependencies,
                summary=r.summary,
                description=r.description,
                response_description=r.response_description,
                responses=r.responses,
                deprecated=r.deprecated,
                methods=r.methods,
                operation_id=r.operation_id,
                response_model_include=r.response_model_include,
                response_model_exclude=r.response_model_exclude,
                response_model_by_alias=r.response_model_by_alias,
                response_model_exclude_unset=r.response_model_exclude_unset,
                response_model_exclude_defaults=r.response_model_exclude_defaults,
                response_model_exclude_none=r.response_model_exclude_none,
                include_in_schema=r.include_in_schema,
                response_class=r.response_class,
                name=r.name,
                callbacks=r.callbacks,
                openapi_extra=r.openapi_extra,
                generate_unique_id_function=r.generate_unique_id_function,
            )
    # 독립 전용판: 기존 추출 라우터의 export 이름/등록 순서는 그대로 둔다.
    from . import preassess_edition
    preassess_edition.install(app)
