from scigent.external.docling.models.base_layout_model import BaseLayoutModel
from scigent.external.docling.models.factories.base_factory import BaseFactory


class LayoutFactory(BaseFactory[BaseLayoutModel]):
    def __init__(self, *args, **kwargs):
        super().__init__("layout_engines", *args, **kwargs)
