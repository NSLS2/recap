"""Declarative template files and client-side child generation."""

from .generators import GeneratorRegistry, default_generator_registry
from .loader import TemplateLoadResult

__all__ = ["GeneratorRegistry", "default_generator_registry", "TemplateLoadResult"]
