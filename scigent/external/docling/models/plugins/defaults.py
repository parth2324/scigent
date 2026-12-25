def layout_engines():
    from scigent.external.docling.models.stages.layout.layout_model import LayoutModel
    from scigent.external.docling.models.stages.layout.layout_object_detection_model import (
        LayoutObjectDetectionModel,
    )

    return {
        "layout_engines": [
            LayoutObjectDetectionModel,
            LayoutModel,
        ]
    }


def table_structure_engines():
    from scigent.external.docling.models.stages.table_structure.table_structure_model import (
        TableStructureModel,
    )

    return {
        "table_structure_engines": [
            TableStructureModel,
        ]
    }
