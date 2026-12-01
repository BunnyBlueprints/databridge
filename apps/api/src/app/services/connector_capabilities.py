"""Central connector capability registry for DataBridge pipeline validation and UI."""

from app.schemas.connection_test import ConnectorType
from app.schemas.pipelines import ConnectorCapability, ConnectorCapabilityListResponse

_CONNECTOR_CAPABILITIES: dict[ConnectorType, ConnectorCapability] = {
    "PostgreSQL": ConnectorCapability(
        connectorType="PostgreSQL",
        canDiscoverSchemas=True,
        canExtractData=True,
        canWriteData=True,
        supportsInsertOnly=True,
        supportsUpsert=True,
        supportsReplaceDataset=False,
        supportsIncrementalTimestamp=True,
        supportsIncrementalMonotonicId=True,
        supportsConflictKeys=True,
        supportsTransactionalWrites=True,
        supportedObjectTypesForWrite=["table"],
        executionImplemented=True,
        incrementalExecutionImplemented=True,
        restrictions=[
            (
                "Full-load and incremental (timestamp & monotonic ID) execution supported "
                "and live-tested on PostgreSQL 16."
            ),
            "SQL views are read-only sources and cannot be selected as pipeline destinations.",
            "Replace-dataset write strategy is deferred in v1.",
        ],
    ),
    "MySQL": ConnectorCapability(
        connectorType="MySQL",
        canDiscoverSchemas=True,
        canExtractData=True,
        canWriteData=True,
        supportsInsertOnly=True,
        supportsUpsert=True,
        supportsReplaceDataset=False,
        supportsIncrementalTimestamp=True,
        supportsIncrementalMonotonicId=True,
        supportsConflictKeys=True,
        supportsTransactionalWrites=True,
        supportedObjectTypesForWrite=["table"],
        executionImplemented=False,
        incrementalExecutionImplemented=False,
        restrictions=[
            (
                "MySQL extractor and writer (including incremental SQL queries) are implemented "
                "and unit-tested only; live MySQL verification is unavailable in this environment."
            ),
            "SQL views are read-only sources and cannot be selected as pipeline destinations.",
            "Replace-dataset write strategy is deferred in v1.",
        ],
    ),
    "MongoDB": ConnectorCapability(
        connectorType="MongoDB",
        canDiscoverSchemas=True,
        canExtractData=True,
        canWriteData=True,
        supportsInsertOnly=True,
        supportsUpsert=True,
        supportsReplaceDataset=False,
        supportsIncrementalTimestamp=True,
        supportsIncrementalMonotonicId=True,
        supportsConflictKeys=True,
        supportsTransactionalWrites=False,
        supportedObjectTypesForWrite=["collection"],
        executionImplemented=True,
        incrementalExecutionImplemented=True,
        restrictions=[
            (
                "Full-load and incremental (timestamp & monotonic ID) execution supported "
                "and live-tested against MongoDB 8.0."
            ),
            "Upsert conflict keys must target '_id' or indexed unique fields.",
            "Multi-document destination transactions are not assumed across batch writes.",
        ],
    ),
    "REST API": ConnectorCapability(
        connectorType="REST API",
        canDiscoverSchemas=True,
        canExtractData=True,
        canWriteData=False,
        supportsInsertOnly=False,
        supportsUpsert=False,
        supportsReplaceDataset=False,
        supportsIncrementalTimestamp=False,
        supportsIncrementalMonotonicId=False,
        supportsConflictKeys=False,
        supportsTransactionalWrites=False,
        supportedObjectTypesForWrite=[],
        executionImplemented=False,
        restrictions=[
            (
                "REST API destination writes are not supported without explicit write endpoint "
                "contracts."
            ),
            "Incremental cursor pushdown is not supported for generic REST API sources in v1.",
            "Runtime sync execution is not yet implemented (Task 07).",
        ],
    ),
    "CSV": ConnectorCapability(
        connectorType="CSV",
        canDiscoverSchemas=True,
        canExtractData=False,
        canWriteData=False,
        supportsInsertOnly=False,
        supportsUpsert=False,
        supportsReplaceDataset=False,
        supportsIncrementalTimestamp=False,
        supportsIncrementalMonotonicId=False,
        supportsConflictKeys=False,
        supportsTransactionalWrites=False,
        supportedObjectTypesForWrite=[],
        executionImplemented=False,
        restrictions=[
            "CSV uses transient file uploads for schema discovery; raw files are never persisted.",
            "CSV cannot be used as a persistent pipeline source or destination in v1.",
        ],
    ),
    "JSON": ConnectorCapability(
        connectorType="JSON",
        canDiscoverSchemas=True,
        canExtractData=False,
        canWriteData=False,
        supportsInsertOnly=False,
        supportsUpsert=False,
        supportsReplaceDataset=False,
        supportsIncrementalTimestamp=False,
        supportsIncrementalMonotonicId=False,
        supportsConflictKeys=False,
        supportsTransactionalWrites=False,
        supportedObjectTypesForWrite=[],
        executionImplemented=False,
        restrictions=[
            "JSON uses transient file uploads for schema discovery; raw files are never persisted.",
            "JSON cannot be used as a persistent pipeline source or destination in v1.",
        ],
    ),
}


class ConnectorCapabilityRegistry:
    """Central authoritative lookup for connector read, write, and sync capabilities."""

    def get(self, connector_type: str) -> ConnectorCapability | None:
        """Return capability descriptor for a connector type, or None if unknown."""
        return _CONNECTOR_CAPABILITIES.get(connector_type)  # type: ignore[arg-type]

    def list_all(self) -> ConnectorCapabilityListResponse:
        """Return ordered capability descriptors across all supported connector types."""
        return ConnectorCapabilityListResponse(items=list(_CONNECTOR_CAPABILITIES.values()))


_DEFAULT_REGISTRY = ConnectorCapabilityRegistry()


def get_connector_capability_registry() -> ConnectorCapabilityRegistry:
    """Return the shared connector capability registry instance."""
    return _DEFAULT_REGISTRY
