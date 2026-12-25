from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Generic, Protocol

from docling_core.types.doc import (
    DocItem,
    DoclingDocument,
    NodeItem,
    PictureItem,
)
from typing_extensions import TypeVar

from scigent.external.docling.datamodel.base_models import (
    ItemAndImageEnrichmentElement,
    Page,
)
from scigent.external.docling.datamodel.document import ConversionResult
from scigent.external.docling.datamodel.pipeline_options import BaseOptions
from scigent.external.docling.datamodel.settings import settings


class BaseModelWithOptions(Protocol):
    @classmethod
    def get_options_type(cls) -> type[BaseOptions]: ...

    def __init__(self, *, options: BaseOptions, **kwargs): ...


class BasePageModel(ABC):
    @abstractmethod
    def __call__(self, conv_res: ConversionResult, page_batch: Iterable[Page]) -> Iterable[Page]:
        pass


EnrichElementT = TypeVar("EnrichElementT", default=NodeItem)


class GenericEnrichmentModel(ABC, Generic[EnrichElementT]):
    elements_batch_size: int = settings.perf.elements_batch_size

    @abstractmethod
    def is_processable(self, doc: DoclingDocument, element: NodeItem) -> bool:
        pass

    @abstractmethod
    def prepare_element(self, conv_res: ConversionResult, element: NodeItem) -> EnrichElementT | None:
        pass

    @abstractmethod
    def __call__(self, doc: DoclingDocument, element_batch: Iterable[EnrichElementT]) -> Iterable[NodeItem]:
        pass


class BaseEnrichmentModel(GenericEnrichmentModel[NodeItem]):
    def prepare_element(self, conv_res: ConversionResult, element: NodeItem) -> NodeItem | None:
        if self.is_processable(doc=conv_res.document, element=element):
            return element
        return None


class BaseItemAndImageEnrichmentModel(GenericEnrichmentModel[ItemAndImageEnrichmentElement]):
    images_scale: float
    expansion_factor: float = 0.0

    def prepare_element(self, conv_res: ConversionResult, element: NodeItem) -> ItemAndImageEnrichmentElement | None:
        if not self.is_processable(doc=conv_res.document, element=element):
            return None

        assert isinstance(element, DocItem)

        # Allow the case of documents without page images but embedded images (e.g. Word and HTML docs)
        if isinstance(element, PictureItem):
            embedded_im = element.get_image(conv_res.document)
            if embedded_im is not None:
                return ItemAndImageEnrichmentElement(item=element, image=embedded_im)
            elif len(element.prov) == 0:
                return None

        # Crop the image form the page
        element_prov = element.prov[0]
        bbox = element_prov.bbox
        expanded_bbox = bbox.expand_by_scale(self.expansion_factor, self.expansion_factor)

        page_ix = element_prov.page_no - conv_res.pages[0].page_no
        cropped_image = conv_res.pages[page_ix].get_image(scale=self.images_scale, cropbox=expanded_bbox)

        # Allow for images being embedded without the page backend or page images
        if cropped_image is None and isinstance(element, PictureItem):
            embedded_im = element.get_image(conv_res.document)
            if embedded_im is not None:
                return ItemAndImageEnrichmentElement(item=element, image=embedded_im)
            else:
                return None

        # Return the proper cropped image
        return ItemAndImageEnrichmentElement(item=element, image=cropped_image)
