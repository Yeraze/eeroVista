"""
Monkey-patch for eero-client library to fix Pydantic 2.8.2 compatibility.

Bug: eero-client 2.2.2 uses TypeAdapter(list[type(model)]) which fails with Pydantic 2.8.2
Fix: Change to TypeAdapter(list[model])

Bug: eero-client models don't allow None for amazon_directed_id and premium_details.interval
Fix: Make these fields Optional to support shared admin accounts

This patch must be imported before any eero-client usage.
"""

import logging
from copy import copy
from typing import Any, Optional

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.errors import PydanticSchemaGenerationError

logger = logging.getLogger(__name__)

# Get version for patch logging
try:
    from src import __version__
except ImportError:
    __version__ = "unknown"


def patch_pydantic_models():
    """
    Patch eero-client Pydantic models to allow None values for optional fields.

    This fixes validation errors when accessing accounts as a shared admin on
    Amazon-linked networks, where amazon_directed_id and premium_details.interval
    are None instead of strings.
    """
    try:
        print(f"[PATCH v{__version__}] Importing eero-client Pydantic models...")
        from eero.client.models import Account, NetworkInfo
        from eero.client.models.account import PremiumDetails
        from pydantic.fields import FieldInfo

        print(f"[PATCH v{__version__}] Patching eero-client Pydantic models for Optional fields")
        logger.info("Patching eero-client Pydantic models for Optional fields")

        # Patch NetworkInfo.amazon_directed_id to be Optional
        if hasattr(NetworkInfo, '__annotations__'):
            if 'amazon_directed_id' in NetworkInfo.__annotations__:
                NetworkInfo.__annotations__['amazon_directed_id'] = Optional[str]
                # Also update the field info to allow None
                if hasattr(NetworkInfo, 'model_fields') and 'amazon_directed_id' in NetworkInfo.model_fields:
                    field_info = NetworkInfo.model_fields['amazon_directed_id']
                    # Create new FieldInfo that allows None
                    NetworkInfo.model_fields['amazon_directed_id'] = FieldInfo(
                        annotation=Optional[str],
                        default=None,
                        metadata=field_info.metadata if hasattr(field_info, 'metadata') else []
                    )
                logger.debug("Patched NetworkInfo.amazon_directed_id to Optional[str]")

        # Patch PremiumDetails.interval to be Optional
        if hasattr(PremiumDetails, '__annotations__'):
            if 'interval' in PremiumDetails.__annotations__:
                PremiumDetails.__annotations__['interval'] = Optional[str]
                # Also update the field info to allow None
                if hasattr(PremiumDetails, 'model_fields') and 'interval' in PremiumDetails.model_fields:
                    field_info = PremiumDetails.model_fields['interval']
                    # Create new FieldInfo that allows None
                    PremiumDetails.model_fields['interval'] = FieldInfo(
                        annotation=Optional[str],
                        default=None,
                        metadata=field_info.metadata if hasattr(field_info, 'metadata') else []
                    )
                logger.debug("Patched PremiumDetails.interval to Optional[str]")

        # Rebuild the models with updated annotations - force full rebuild.
        # Account must also be rebuilt because it embeds NetworkInfo/PremiumDetails;
        # its compiled validator still references the original str-only schemas otherwise.
        NetworkInfo.model_rebuild(force=True)
        PremiumDetails.model_rebuild(force=True)
        Account.model_rebuild(force=True)

        print(f"[PATCH v{__version__}] ✓ Pydantic model patches applied successfully")
        logger.info("Pydantic model patches applied successfully")

    except Exception as e:
        print(f"[PATCH v{__version__}] ✗ Could not patch Pydantic models: {e}")
        logger.warning(f"Could not patch Pydantic models (non-critical): {e}")


def patch_eero_client():
    """Apply runtime patch to fix eero-client Pydantic compatibility."""
    try:
        print(f"[PATCH v{__version__}] Applying eero-client Pydantic 2.8.2 compatibility patch...")
        from eero.client.routes import method_factory
        from eero.client.routes.routes import GET_RESOURCES, POST_RESOURCES, Resource
        from eero.client.models import ErrorMeta

        logger.info("Applying eero-client Pydantic 2.8.2 compatibility patch")

        # Store reference to original make_method for debugging
        original_make_method = method_factory.make_method

        def patched_make_method(method: str, action: str, resource: Resource, **kwargs: Any):
            """Patched version of make_method with fixed TypeAdapter usage."""
            method = copy(method)
            action = copy(action)
            resource = copy(resource)

            def func(self, **kwargs: str) -> None | dict[str, Any] | BaseModel | list[BaseModel]:
                url, model = resource
                for key, value in kwargs.items():
                    url = url.replace("<{}>".format(key), str(value))

                result = self.refreshed(lambda: self.client.request(method, url))

                if model is not None:
                    try:
                        if isinstance(result, list):
                            # FIX: Use list[model] instead of list[type(model)]
                            return TypeAdapter(list[model]).validate_python(result)  # type: ignore
                        return model.model_validate(result)  # type: ignore
                    except PydanticSchemaGenerationError as e:
                        # Schema generation failed - this is the known bug, return raw data
                        logger.debug(f"Schema generation failed for {action}, returning raw data (expected)")
                        return result
                    except ValidationError as e:
                        if model == ErrorMeta:
                            logger.warning(f"Not Implemented: {action} (expected error)")
                            return result
                        # Validation failed - return raw data instead of crashing
                        logger.debug(f"Validation failed for {action}, returning raw data: {e}")
                        return result
                    except Exception as e:
                        logger.error(
                            "[%s] Unexpected error: %s",
                            action,
                            e,
                            exc_info=False,
                        )
                        # Return raw data as fallback
                        return result
                return result

            return lambda self, **caller_kwargs: func(self, **kwargs, **caller_kwargs)

        # Apply the patch. Must patch both the source module AND every importer
        # that did `from ..routes.method_factory import make_method`, because
        # those have their own local name binding to the original function.
        method_factory.make_method = patched_make_method

        try:
            import eero.client.clients.eero as eero_module
            eero_module.make_method = patched_make_method
        except ImportError as e:
            logger.warning(f"Could not patch eero.client.clients.eero.make_method: {e}")

        print(f"[PATCH v{__version__}] ✓ eero-client patch applied successfully")
        logger.info("eero-client patch applied successfully")

    except Exception as e:
        print(f"[PATCH v{__version__}] ✗ Failed to patch eero-client: {e}")
        logger.error(f"Failed to patch eero-client: {e}")
        raise


def patch_http_timeouts():
    """Enforce connect/read timeouts on every eero API request."""
    from src.eero_client.http import install_http_timeouts

    connect, read = install_http_timeouts()
    print(f"[PATCH v{__version__}] ✓ eero API HTTP timeouts: connect={connect}s read={read}s")


# Apply patches immediately when module is imported
patch_pydantic_models()
patch_eero_client()
patch_http_timeouts()
