"""MES coordination entry point."""

from __future__ import annotations

import sys
from pathlib import Path

_SOURCE_ROOT = str(Path(__file__).resolve().parent / "src")
if _SOURCE_ROOT not in sys.path:
    sys.path.insert(0, _SOURCE_ROOT)

from lampline.mes import (
    CustomerPriority,
    MESService,
    PRODUCT_VARIANTS,
    ProductVariantSpecification,
)


def main() -> int:
    print("Adaptive Smart Desk Lamp MES")
    print("Available variants:")
    for specification in PRODUCT_VARIANTS.values():
        print(f"- {specification.variant.value}: {', '.join(specification.features)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
