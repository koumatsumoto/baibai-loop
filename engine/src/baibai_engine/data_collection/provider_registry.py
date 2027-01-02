"""List acquisition capabilities from their owners, without constructing clients.

The catalog selects active source requests. A registered adapter alone does not
activate a source or give it permission to fetch.
"""

from __future__ import annotations

from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.boj.timeseries import BojTimeSeriesSource
from baibai_engine.data_collection.providers.boj.workbooks import BojSource
from baibai_engine.data_collection.providers.cao_consumer_confidence import (
    CaoConsumerConfidenceSource,
)
from baibai_engine.data_collection.providers.cftc import CftcSource
from baibai_engine.data_collection.providers.cic_installment import CicInstallmentSource
from baibai_engine.data_collection.providers.ecb.fx import EcbFxSource
from baibai_engine.data_collection.providers.estat.api import EStatSource
from baibai_engine.data_collection.providers.estat.dashboard import EStatDashboardSource
from baibai_engine.data_collection.providers.federal_reserve.h15 import FrbH15Source
from baibai_engine.data_collection.providers.fred import FredSource
from baibai_engine.data_collection.providers.jquants.flows import JQuantsFlowsSource
from baibai_engine.data_collection.providers.jquants.indices import JQuantsIndicesSource
from baibai_engine.data_collection.providers.jquants.options import OptionChainSource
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
from baibai_engine.data_collection.providers.mof.jgb import MofJgbSource
from baibai_engine.data_collection.providers.multpl import MultplSource
from baibai_engine.data_collection.providers.nikkei.indices import NikkeiIndexesSource
from baibai_engine.data_collection.providers.oecd_bop import OecdBopSource
from baibai_engine.data_collection.providers.spglobal.pmi import SpGlobalPmiSource
from baibai_engine.data_collection.providers.tsr.bankruptcies import TsrBankruptciesSource
from baibai_engine.data_collection.providers.university_of_michigan.sentiment import UmichScaSource
from baibai_engine.data_collection.providers.world_bis_cn_property import WorldBisCnPropertySource
from baibai_engine.data_collection.providers.world_jp_customs_trade import WorldJpCustomsTradeSource
from baibai_engine.data_collection.providers.world_macro import WorldMacroSource
from baibai_engine.data_collection.providers.world_nbs_property import WorldNbsPropertySource
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    WorldOecdEmploymentRateSource,
)
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    WorldOecdFixedCapitalFormationSource,
)
from baibai_engine.data_collection.providers.world_policy_official import WorldPolicyOfficialSource
from baibai_engine.data_collection.providers.world_us_tic import WorldUsTicMonthlySource
from baibai_engine.data_collection.providers.world_wdi_asean_annual import WorldWdiAseanAnnualSource
from baibai_engine.data_collection.providers.yahoo import YahooChartSource
from baibai_engine.data_collection.providers.zenshinhoren import ZenshinhorenCreditGuaranteeSource
from baibai_engine.data_collection.transport.context import IndicatorsProviderError

NATIVE_RECORD_PROVIDERS = (
    BojTimeSeriesSource,
    BojSource,
    CftcSource,
    EcbFxSource,
    EStatSource,
    EStatDashboardSource,
    FrbH15Source,
    FredSource,
    JQuantsFlowsSource,
    JQuantsIndicesSource,
    MofJgbSource,
    MultplSource,
    NikkeiIndexesSource,
    UmichScaSource,
    YahooChartSource,
)


# Document acquisition has three distinct common calling contracts. PMI's
# bounded recovery metadata and start date remain its own explicit contract.
DOCUMENT_END_PROVIDERS = (
    CaoConsumerConfidenceSource,
    MetiCommerceChannelsSource,
    MetiItaFoodDemandSource,
    MetiPlasticFilmSource,
    MhlwDispensingMediasSource,
    MlitExistingHousingSource,
    MlitPrimeOrdersSource,
    ZenshinhorenCreditGuaranteeSource,
    WorldMacroSource,
    OecdBopSource,
    WorldPolicyOfficialSource,
    WorldJpCustomsTradeSource,
    WorldUsTicMonthlySource,
    WorldNbsPropertySource,
    WorldBisCnPropertySource,
    WorldWdiAseanAnnualSource,
    WorldOecdEmploymentRateSource,
    WorldOecdFixedCapitalFormationSource,
)
DOCUMENT_NO_RANGE_PROVIDERS = (MatsuiMarginSource, TsrBankruptciesSource)
DOCUMENT_STREAM_END_PROVIDERS = (CicInstallmentSource, MhlwLaborEconomySource)


def provider_spec(name: str) -> ProviderSpec:
    for spec in registered_specs():
        if spec.name == name:
            return spec
    raise IndicatorsProviderError(f"unsupported indicator provider: {name}")


def registered_specs() -> tuple[ProviderSpec, ...]:
    return (
        *(provider.spec for provider in NATIVE_RECORD_PROVIDERS),
        SpGlobalPmiSource.spec,
        *(provider.spec for provider in DOCUMENT_END_PROVIDERS),
        *(provider.spec for provider in DOCUMENT_NO_RANGE_PROVIDERS),
        *(provider.spec for provider in DOCUMENT_STREAM_END_PROVIDERS),
        OptionChainSource.spec,
    )
