"""Original-document acquisition, without extracting indicator values."""

from collections.abc import Iterator, Mapping
from datetime import date

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers.cao_consumer_confidence import (
    CaoConsumerConfidenceSource,
)
from baibai_engine.data_collection.providers.cic_installment import CicInstallmentSource
from baibai_engine.data_collection.providers.matsui.margin import MatsuiMarginSource
from baibai_engine.data_collection.providers.meti_commerce_channels import (
    MetiCommerceChannelsSource,
)
from baibai_engine.data_collection.providers.meti_ita_food_demand import MetiItaFoodDemandSource
from baibai_engine.data_collection.providers.meti_plastic_film import MetiPlasticFilmSource
from baibai_engine.data_collection.providers.mhlw_dispensing_medias import (
    MhlwDispensingMediasSource,
)
from baibai_engine.data_collection.providers.mhlw_labor_economy import MhlwLaborEconomySource
from baibai_engine.data_collection.providers.mlit_existing_housing import MlitExistingHousingSource
from baibai_engine.data_collection.providers.mlit_prime_orders import MlitPrimeOrdersSource
from baibai_engine.data_collection.providers.spglobal.pmi import SpGlobalPmiSource
from baibai_engine.data_collection.providers.tsr.bankruptcies import TsrBankruptciesSource
from baibai_engine.data_collection.providers.zenshinhoren import ZenshinhorenCreditGuaranteeSource
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
)
from baibai_engine.data_collection.transport.context import FetchContext, IndicatorsProviderError


def fetch_source_documents(
    source: SourceDefinition,
    *,
    start: date,
    end: date,
    context: FetchContext,
    reusable: Mapping[str, SourceDocumentMetadata],
) -> Iterator[SourceDocument]:
    if source.provider == "spglobal_pmi":
        yield from SpGlobalPmiSource().fetch_documents(
            source,
            start=start,
            end=end,
            session=context.session,
            context=context,
            reusable=reusable,
        )
    elif source.provider == "cao_consumer_confidence":
        yield CaoConsumerConfidenceSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "cic_installment":
        yield from CicInstallmentSource().fetch_documents(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "tsr_bankruptcies":
        yield TsrBankruptciesSource().fetch_document(
            source, session=context.session, context=context
        )
    elif source.provider == "meti_commerce_channels":
        yield MetiCommerceChannelsSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "meti_ita_food_demand":
        yield MetiItaFoodDemandSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "meti_plastic_film":
        yield MetiPlasticFilmSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "mlit_prime_orders":
        yield MlitPrimeOrdersSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "zenshinhoren_credit_guarantee":
        yield ZenshinhorenCreditGuaranteeSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "mhlw_dispensing_medias":
        yield MhlwDispensingMediasSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "mhlw_labor_economy":
        yield from MhlwLaborEconomySource().fetch_documents(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "mlit_existing_housing":
        yield MlitExistingHousingSource().fetch_document(
            source, end=end, session=context.session, context=context
        )
    elif source.provider == "matsui_margin":
        # This is a current page, never a day-by-day history traversal.
        yield MatsuiMarginSource().fetch_document(source, session=context.session, context=context)
    else:
        raise IndicatorsProviderError(f"unsupported document source provider: {source.provider}")
