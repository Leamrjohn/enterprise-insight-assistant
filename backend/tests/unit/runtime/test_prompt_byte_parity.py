"""A1b: byte-for-byte parity matrix across all migrated system prompts and flags."""

from __future__ import annotations

import hashlib
import itertools
import json
from datetime import date

import pytest
from app.core.settings import get_settings
from app.modules.analysis.action_loop import _build_system_prompt
from app.modules.analysis.catalog.entity_values import (
    AmbiguousEntityMatch,
    EntityGrounding,
    ShortNameMatch,
    planner_entity_instruction,
)
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data import sql_generation as sg
from app.modules.analysis.data import tool_agent as data_tool_agent
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.planner import period, planning
from app.modules.analysis.planner import tool_agent as planner_tool_agent
from app.modules.evaluation import semantic_judge
from app.modules.knowledge import agent as knowledge_agent
from app.modules.reporting import semantic_review_service as srs
from app.modules.reporting.semantic_review import SQLSemanticReview
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.prompts import PROMPTS_DIR, PromptRegistry, get_prompt_registry


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


CATALOG = SnapshotCatalog(
    tables={
        "sales_orders": frozenset(
            {"id", "customer_id", "order_date", "total_amount", "status"}
        ),
        "customers": frozenset({"id", "name", "region", "industry"}),
    },
    joins=frozenset({("sales_orders", "customer_id", "customers", "id")}),
    entity_values=(("customers.name", "华东医疗器械客户009"),),
)

PLAIN_CATALOG = SnapshotCatalog(
    tables=CATALOG.tables,
    joins=CATALOG.joins,
)

FLAGS = (
    "sql_machine_column_names_enabled",
    "sql_multi_metric_enabled",
    "sql_join_rules_enabled",
    "metric_gate_relaxed_enabled",
)

EXPECTED_CONSTANTS = {
    "SQL_ALIAS_RULE": "25e9e1c00d5b8a65d2b6526ad09328f75cb436294899ca35f66057ade01ea7c3",
    "SQL_COLUMN_NAME_RULE": "4f1e02d8bc6cc062f0d6fa2182a978b119c43b4f1aef1191377ff7f87bc1057d",
    "SQL_PURPOSE_RULE": "54fe6fbea32aca33f67bc65099f2bd8407624189b4d8209fabb501af2b803a38",
    "SQL_NO_WRITE_RULE": "02104f4a4f71a4a675276af032d821037d4c7238747edb7fe12f093e7b69947a",
    "SQL_METRIC_REF_RULE": "c171a69810b7910fb063c37505d11b91e0e7aa9739f45f91002f7e84aa2e5142",
    "SQL_MULTI_METRIC_RULE": "cb4bcaa1b6c568affd920209ec3e715cede99e150337131862d0f1a698dfc1ca",
    "SQL_JOIN_RULE": "3b417a14dfffbff717b38bb26b15db06794a32c259d6cb6d5cfaac78039c2aae",
    "SQL_NUMERIC_ASSERTION_RULE": "bfa1f9c7fe7d2904facd59dd4fbab287522f311f87bbf073cf2488c5e1086588",
    "SQL_DATE_RULE": "8c905b01b13a5958103be4ce4dc23689c9ff6eccaa154ddd33ecf9bd2b8ae1e4",
    "SQL_UNREGISTERED_RULE": "bd1a0e0c7d65d81933f7de4378aabe97df6d2e62482d6bfd67315527a1684312",
    "UNCLEAR_PART_NOTE": "35c427edcf406d2a0d8cec3b6f4932f2c2c2ce8a68c5dcb16111d172ec6fed25",
    "TOOL_LOOP_NOTE": "0ff203fc879acae6d21d1377bc1db04e55a500d34f68d41b3da459c2cbd84281",
    "PERIOD_FORMAT": "e63fc2ffdeb8a465f9bd33e7c824c2a7081b7071c5484f37f035fd595d12ec3b",
    "RELATIVE_PERIOD_RULE": "b2d647ad5e7f0a0cb76887a48fa36760b7d047b9f838f993a1d8896e4e909cc8",
    "NO_PERIOD_RULE": "5d45e347cf943b0da0236f71c8b8196de45b3e9f67588b12a84769652c306932",
    "CONFIRMED_FACTS_RULES": "0527da0a9d2e15f9acf20d3d4b9c5d8f20d9d4809170a5c5d633b65db8f118d1",
    "_OTHER_TABLES_NOTE": "0049684e756314600d9db2c209606ef47d921a18a4281a99ac3d398ef516d4ae",
    "_UNREGISTERED_METRIC_NOTE": "5b35ab3345da5c260ba5e3c0452209919f96143ad2652572cc64ec6aaa519879",
    "_REVIEW_HISTORY_NOTE": "ad2a1475875af37fcb02a8cb70fdba0531219ae976bef0dbc5a2bdac5e74eb75",
    "_REVIEW_TODAY_NOTE": "7b4538e4743357639445b5ac766da7b56f476f3ce8f2a238a025236ccb0e2d39",
    "_REVIEW_UNCLEAR_NOTE": "7c17f6779f73e6263290e1a32276d7a5f8c7820101ad73cc1aa5ce81866dbe31",
    "_REVIEW_DOCUMENT_NOTE": "d5ee967ef853b457b1b77f205efca94663ea1bf52609d4947d75575792c2274c",
    "_JUDGE_SYSTEM_PROMPT": "aeb8d3680709c5c0c8c7cb1c4d00e09f2c5dbde37217d4529e0f20f3314bfd34",
}

EXPECTED_SQL_DEFAULT = {
    "0000": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0001": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0010": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0011": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0100": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0101": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0110": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "0111": "d115dbef22b83dd7b78e17a94063132cad56b3290ffa12d523b8402d0d4253a7",
    "1000": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1001": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1010": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1011": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1100": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1101": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1110": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
    "1111": "bf760176f0b3e631f65f573f0cea38a376b056e89fecc64fc398aa8372194924",
}

EXPECTED_SQL_SNAPSHOT = {
    "0000:full_none_q": "cb22c37ee4777081aafcf3be5f2dd3ef8a994a782a20e7af08c1499dc3abb61d",
    "0000:subset_bal_q": "668c76c08ef7486100abfa490e4030c5b26479d64edee6e4e8f98fd5be65742a",
    "0001:full_none_q": "63c82db897e57db274904e90c4ab52887928f3ff6a0c1facd9d52a1654445d1b",
    "0001:subset_bal_q": "44b5e8c067253239cfc70c9dbc39260802cca13b0b66ee288002f09309349d67",
    "0010:full_none_q": "297095c9e52635dee6412cde37f7536d6c37f23af441213853e38bff3fe9d1df",
    "0010:subset_bal_q": "dc0ca03c49c4fa8a0dddb166a0d1a0f79dc6a4507cb22e5f9b78b7c10e48e2b2",
    "0011:full_none_q": "ab67d0eb9d08d8a6e2b9d2ca3978fadd7b75771552d1248c56c49c82fc21323d",
    "0011:subset_bal_q": "99f2015318da4a8a3e4cfed836eb5b93fe35eb4973accce4c3df54c1b5014b10",
    "0100:full_none_q": "80b879c0cff63c9f7a4d6e9fa42f2b69bbb6c847ef41a3ff43889e946751a235",
    "0100:subset_bal_q": "5cf307b10f95f5ceafb132f3e1d3751ed494f8d25d3b18ce0812b554ca4cfd1e",
    "0101:full_none_q": "09ecefde90ab843b9c9d29e2209fb472c4c3ed77db875a600e43d29343847ba3",
    "0101:subset_bal_q": "e73ded0bc27175039928ba558593b6cc157de983bcaceb958c3d74c347b7b84c",
    "0110:full_none_q": "8c611b6059eefc4bca5bf8c971e66e8de8ea01a697191cfaadf518626fb47b4c",
    "0110:subset_bal_q": "8477029a16bb98ba4967e18e2a1c2bc3ba104a2a914d369566a2d2763569e46c",
    "0111:full_none_q": "1f4f2b07f65c1ce5f05701304e4cbaa4b8dcd221228493fe2e92a92e3edc69cf",
    "0111:subset_bal_q": "97796daa0d39721cd8fb7fa433ebd9221a7591c8926cd91a5047e6445e364190",
    "1000:full_none_q": "67b56e0b7320bf02ac15cea255384df35b97d456b28015f107e2bf7b9b864de3",
    "1000:subset_bal_q": "01b7565cc95dec1330e585282d55679b66692c7ce0870a542d85ad801413856c",
    "1001:full_none_q": "908b7a6f1c4c9c97dc8a1ba390f6d74df2601be8922aed9dea479488f9bf231c",
    "1001:subset_bal_q": "effc45b8cb1801a32ee3de3c3217d3e579815ef5f193a8392757ba6b1ef433f3",
    "1010:full_none_q": "3a911b3b15fae17dada3652e1726ac5f921f69f9de9cd661149feb4854cc49ce",
    "1010:subset_bal_q": "cf4152c2a304c40e34a20ff396b08c97ed99656c429da2fcb20d33626ec9d041",
    "1011:full_none_q": "0d18a6b6faa42388e5b509f0db841eddae536c7ffeee1af442b7286ebbe923c9",
    "1011:subset_bal_q": "094486bbd87c62f580f2bfda2667ace6a79790e7b0ccc9930551661789dd2bd1",
    "1100:full_none_q": "dbaac814e7246efe7365e6049b0a18959f96fa44ecd3e5d448d2cde016f6c69c",
    "1100:subset_bal_q": "2c33f41b232b634b5b921c3a3e60de2f2ba317e5597ce041e5f08625994b35e5",
    "1101:full_none_q": "2e9f49ee3d197930692280fd19c98a839ec5304c50ba9bed1c7b93648df2f797",
    "1101:subset_bal_q": "03d08a135c7eb5a9994dab2833f89e4eb066e84b2f1bb5f88d6b0bf06975f187",
    "1110:full_none_q": "374f10f385daf6e869375aecefd687c4d508a62d98a525d2e6c81cf5db301f2f",
    "1110:subset_bal_q": "de0738414169d2de07204758ae0aaa9cc2356103cebff5e08715dac167036679",
    "1111:full_none_q": "4747ef6c1995d8d985261b1d848e3c57acb3a8276e1eb65373e0645e24d35a54",
    "1111:subset_bal_q": "798c6b9a6a23dcd2ca08522ad57d2096ee1f754347422d9c7b7e85778f40b1ff",
}

EXPECTED_DATA_TOOL = {
    "0000:none": "b03993e160a9faf9876c08e5c4259975f9c315b3b47dfb0b3f99737958c66183",
    "0000:customers": "ac0306c2e622f83f4290e13f9549ac743b0f11188813f8b02ca07bed8b768fff",
    "0001:none": "c5fe69f22f2c3d84b184abce2cd8e83c329a4ede81869d2338481c2d03cd054b",
    "0001:customers": "db591f44d3c768a42e7a94f6262fa8af3790aef48ca637413f9fdef5da8e32e5",
    "0010:none": "3de8a2f844f9fda04d2e602f7c5c7bb5f027a8503276639ac783d5d67a2e2b64",
    "0010:customers": "990e5987df089659209124e217caa6558d0a579f4450a9d77bd9e72fa8674596",
    "0011:none": "acd8f3b4141999c8cf41270667e3c70555895a542bf58e1bb98523de9d609170",
    "0011:customers": "2ce1bec805e2129b4a9eda941dea3207c569dfdd26fc2c172e52263630788e48",
    "0100:none": "86c59a8ff42d6b526fc54dd837c0c6f184ab1c73307ea05246a78e31abfdf2ae",
    "0100:customers": "39f72bbaa17c93717572db378da60018b76f092b93d78e5aa980ff7d95ac7388",
    "0101:none": "6a11b111643978dbe8c6b86f226a9522128cfb296cba8f5748b1ac164c8c66b2",
    "0101:customers": "06303131ca8fa8c4ee834ed9dead6b042f03757463ea069f20a0579e33b59d80",
    "0110:none": "a4b69f69f5dc06057462daf7dfa3c434ebaed38bd0fe47a989061b9e17191746",
    "0110:customers": "285cf20e89266d8eb9dcf840a18037fea508e339bb408bfa290e0c87376f4d92",
    "0111:none": "84af2b5d1bca1a8fd3d2238209f297a410601bcaa955e1d72b05554146f5e700",
    "0111:customers": "7eb07a9372637c449cbe72ffbf45c64ce4cb56dc0cd7419b771e6e556b84c67e",
    "1000:none": "bfc3a111109976f6182f60517c679cfb1e9ea44aeb6849e38d0e9c21feb69eff",
    "1000:customers": "91019fa04922bc86a92f6e48c2c92a02388a16c90af7311143bf7b890cfef2b2",
    "1001:none": "e984b4e7698e6a1e09b7801c7b97acd6b30accdfe4edf5e6382f35bfb658ff7e",
    "1001:customers": "46608267e3a86c38233e4425d10622381a6d408a98ad05476f763735544bb445",
    "1010:none": "30314f116faeddd374631dca6e2f53310f3352f6636f8d5b72926c9ba6696494",
    "1010:customers": "a6d2fd3221ee873627d12168cf84593bee48b4a1bbb74adedfdc62e9faefdd1c",
    "1011:none": "25d0e5fde769fbed1414ebba016c8971a0a5178f6abd31eff8a662504b63ad77",
    "1011:customers": "e5e2d0f3f0e953967a1698f94c84b7c5da8c0eb5eab55065c5ca11322e67f683",
    "1100:none": "ec623948708983acf049e76415b2f926cbb9c00c39820b44b5e380b467cadd5d",
    "1100:customers": "1f0b87807f75138a6de71360ad2bc0d90d2ae9da796f1b05fa68ce5db97ea2ef",
    "1101:none": "184d7321c166aa9754aab6c5a9b93290290c4787cfee1a5d4b8ca74b44d04ad0",
    "1101:customers": "79b09daf90a577d148b967ccecf56aa4c45e37e3b14b67ba97b3e2b73d8434dc",
    "1110:none": "4c21ebb07c31e4c937077d717bd2413352832a65c7874a2656c2205830f38faf",
    "1110:customers": "2a37307305ac6c3a2bcea2d212b8d1fbb6f7e6f708f7e39e96d676c268134c94",
    "1111:none": "aba75cfd9ffba2fb847da7703bf3c709074c99ec2ebcf9a07e17d075d2f6d042",
    "1111:customers": "ab318185b207b685953ad6b299dd5be257a20992762e33cef0dfe8ad16a40263",
}

EXPECTED_ACTION_LOOP = {
    "0000:cat:noseed:doc0:notoday": "3e7c35c7b8b0b3f84833574e5a6d3a298e3a507737ff512c14df53efd98b69fa",
    "0000:cat:noseed:doc0:today": "3e7c35c7b8b0b3f84833574e5a6d3a298e3a507737ff512c14df53efd98b69fa",
    "0000:cat:noseed:doc1:notoday": "75852f4743aa4ca413489b42bfd0ab2d387d1c8300d1de50eec80451c311f358",
    "0000:cat:noseed:doc1:today": "1e988fdf12f018f1a39b8f9b35b2e8b156e761a7d3c59c3c623a041c1c27c135",
    "0000:cat:seed:doc0:notoday": "8fdb59f776e0fe8ebdb6081598fae1876981a435b25aa3507a7a84e8f956fc9b",
    "0000:cat:seed:doc0:today": "8fdb59f776e0fe8ebdb6081598fae1876981a435b25aa3507a7a84e8f956fc9b",
    "0000:cat:seed:doc1:notoday": "818007fa697812b3109d8b7e4fe69e0982288e8ab41d2f24f0602a7cf7295d45",
    "0000:cat:seed:doc1:today": "278dc510a2c73b37a4b708203ddc8df6135cdd639554f5e7616d3647ebcb6654",
    "0000:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0000:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0000:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0000:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0000:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0000:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0000:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0000:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0001:cat:noseed:doc0:notoday": "9fb5383c7b31df9349b6b6b924b2aec3e022b825f2e98ed122fd75dd65c40ffa",
    "0001:cat:noseed:doc0:today": "9fb5383c7b31df9349b6b6b924b2aec3e022b825f2e98ed122fd75dd65c40ffa",
    "0001:cat:noseed:doc1:notoday": "a4675bc73cb094f3a91bdaf21185c1ec71d0304521d4992235340208294dd1f6",
    "0001:cat:noseed:doc1:today": "30cd6fd3f61c54fc8f82ae91bd2cfdf1546d91c45f1892adbf9b95fc219562dd",
    "0001:cat:seed:doc0:notoday": "3753d8b0014d96605869d4de5ec00025d461e4e1458d5174077a1a9d5ee3c159",
    "0001:cat:seed:doc0:today": "3753d8b0014d96605869d4de5ec00025d461e4e1458d5174077a1a9d5ee3c159",
    "0001:cat:seed:doc1:notoday": "5a7594e40446d5e401b742f0823e43d594119ec7ab8cd8eba3545f1df9b6c9a3",
    "0001:cat:seed:doc1:today": "7f4dc7bf793ac9f3958df7c41ef6eff223d033d289ec991f9b7f41f4e0156628",
    "0001:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0001:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0001:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0001:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0001:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0001:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0001:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0001:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0010:cat:noseed:doc0:notoday": "984873662ef59bbfa91609eec5b71fd2c61bb088cc5aa6160fd93e9aadd56f06",
    "0010:cat:noseed:doc0:today": "984873662ef59bbfa91609eec5b71fd2c61bb088cc5aa6160fd93e9aadd56f06",
    "0010:cat:noseed:doc1:notoday": "e5e2a85475e309b0a5dd2f6c7500d36cdb05af22e045bedcfc016c638ac19492",
    "0010:cat:noseed:doc1:today": "17ab2bfcd73fc4102a44b2aeae45d959b468f72fa7687b7a4b1bf75a3d5cf2ae",
    "0010:cat:seed:doc0:notoday": "cc24254bd1089b667cf97cde51d178c2909c1164862c2be561e5764693e8332c",
    "0010:cat:seed:doc0:today": "cc24254bd1089b667cf97cde51d178c2909c1164862c2be561e5764693e8332c",
    "0010:cat:seed:doc1:notoday": "cbe264b713483eb1f4af575299aca2a73f37beff1e6ba72e4ef701de60c11219",
    "0010:cat:seed:doc1:today": "f7800c89e15ba50968bd960e2e2541aca65ec2ac0aacffe69f38a76d61846742",
    "0010:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0010:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0010:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0010:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0010:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0010:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0010:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0010:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0011:cat:noseed:doc0:notoday": "740860b205473f6459873810ede0b9c095d9e8434b0a4bdfdee51533e71e85d0",
    "0011:cat:noseed:doc0:today": "740860b205473f6459873810ede0b9c095d9e8434b0a4bdfdee51533e71e85d0",
    "0011:cat:noseed:doc1:notoday": "3ef80b40e80e10d5f46d423448745a0115a15a1eca174d92043f18f526375836",
    "0011:cat:noseed:doc1:today": "a451cb16603998d1e282345ff5deb149f640ff2084d17d2ac4e55969ab15f05d",
    "0011:cat:seed:doc0:notoday": "f2ea1e9fc7e678f4102f1e53b4c540b501dc0f8686b8a25d5f20628875c613fb",
    "0011:cat:seed:doc0:today": "f2ea1e9fc7e678f4102f1e53b4c540b501dc0f8686b8a25d5f20628875c613fb",
    "0011:cat:seed:doc1:notoday": "fcbd4ce778c800bf10e3e8dcfb56446bd2751a3a73890ed15d25d2a8407e8df8",
    "0011:cat:seed:doc1:today": "85fe46664df06d823d223fe8518ce30c521e6bab2762705b17ff6311d354873b",
    "0011:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0011:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0011:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0011:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0011:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0011:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0011:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0011:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0100:cat:noseed:doc0:notoday": "048f6ca7cb123c496015ef6a9b14a73654b7c4f74df4c01323c8a13aaeb2afc1",
    "0100:cat:noseed:doc0:today": "048f6ca7cb123c496015ef6a9b14a73654b7c4f74df4c01323c8a13aaeb2afc1",
    "0100:cat:noseed:doc1:notoday": "6068902267ca9d79e2ee95091aa9bc7bcbf884ad3ffd0d7103ca01056860ffd0",
    "0100:cat:noseed:doc1:today": "63f9b114bb2321e778723fa7a7f29f2f28348a9744a7105af76405fb6d86a2ab",
    "0100:cat:seed:doc0:notoday": "5ca0693d5d474a8804c7fedde543d87c01e7bece3583a7d62804d4143cbb3c32",
    "0100:cat:seed:doc0:today": "5ca0693d5d474a8804c7fedde543d87c01e7bece3583a7d62804d4143cbb3c32",
    "0100:cat:seed:doc1:notoday": "4c615e3db2b9b73e1baf79bf9ec793dc6f4afbae8e3c28ba4ed737ac176551d7",
    "0100:cat:seed:doc1:today": "6748bdf34351a943b420e5141a2232924308f4a420d928fbf5086f05b9bb7047",
    "0100:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0100:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0100:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0100:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0100:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0100:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0100:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0100:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0101:cat:noseed:doc0:notoday": "f9414aaacb2cf580e5866bdbfbbace6865671bf95ba0ea71177492fbd493a793",
    "0101:cat:noseed:doc0:today": "f9414aaacb2cf580e5866bdbfbbace6865671bf95ba0ea71177492fbd493a793",
    "0101:cat:noseed:doc1:notoday": "e7f47a08bd5ffeab6b809ec4994de3284fff461a88104e2305a34ff274a02d8c",
    "0101:cat:noseed:doc1:today": "82b49dfbf27eb3acbc50de2a2cd48131d3da6d9717a269b20a380676b964855a",
    "0101:cat:seed:doc0:notoday": "f5dc25682646fcfc9ee3f53c7db9a55ed1b66ac5bc44fe5cb957cbb4b3b04214",
    "0101:cat:seed:doc0:today": "f5dc25682646fcfc9ee3f53c7db9a55ed1b66ac5bc44fe5cb957cbb4b3b04214",
    "0101:cat:seed:doc1:notoday": "d33a3b73e8cf0e0be5ac664b3df6a3fb3712cf28c356845af8343436f77d1698",
    "0101:cat:seed:doc1:today": "1b6148d7fcf0e7ffcf2d12ef0b5d58d742d4045185951f0bae1e51d89c2f37c3",
    "0101:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0101:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0101:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0101:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0101:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0101:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0101:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0101:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0110:cat:noseed:doc0:notoday": "b2b12b691d3c98f610fcf7d5c49045e50438e76dee205f71bf83fd4bdc39298e",
    "0110:cat:noseed:doc0:today": "b2b12b691d3c98f610fcf7d5c49045e50438e76dee205f71bf83fd4bdc39298e",
    "0110:cat:noseed:doc1:notoday": "3a5aefd08e5a437bc1426066cdfe064e5dea9298778cf69be34b9e997fdd0f1a",
    "0110:cat:noseed:doc1:today": "5f01720f7cbc8ad341f08b6d6091273b0b04dcb4aa71679c0298aa9f9eaaeec1",
    "0110:cat:seed:doc0:notoday": "70351a963891ad3e90cf1b9d6fa329489ba37ef03a726469bbc1952fd179e3dd",
    "0110:cat:seed:doc0:today": "70351a963891ad3e90cf1b9d6fa329489ba37ef03a726469bbc1952fd179e3dd",
    "0110:cat:seed:doc1:notoday": "8b08f8fa3142b59e66a47e5f51c48592ea5ff4b2bf7e80eb7d5e50094593496f",
    "0110:cat:seed:doc1:today": "0b108268931d1d918b2ffecf45da79074d700dac9ce5414785ce1dffe9bd6c9b",
    "0110:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0110:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0110:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0110:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0110:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0110:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0110:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0110:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0111:cat:noseed:doc0:notoday": "122ae7cdbc7432c173171ec54250aec5d5e285c7602bfff556483a69fd3de2a1",
    "0111:cat:noseed:doc0:today": "122ae7cdbc7432c173171ec54250aec5d5e285c7602bfff556483a69fd3de2a1",
    "0111:cat:noseed:doc1:notoday": "5e2773da06cde67f3ff197ca271d8d23d7cc441aa558616fa28a37d37d3e07bb",
    "0111:cat:noseed:doc1:today": "63c80f1d506be8f70837cd61d9f8c68e5c4adcf30e63a13e9a298685d7755e45",
    "0111:cat:seed:doc0:notoday": "32d8794bff1e0800d31a9ef7bb1d52c174c2c0cd1f4ad0d1c5a6d0b5c7868701",
    "0111:cat:seed:doc0:today": "32d8794bff1e0800d31a9ef7bb1d52c174c2c0cd1f4ad0d1c5a6d0b5c7868701",
    "0111:cat:seed:doc1:notoday": "5d3458dda02e1003e1e5d24bd7cc9a3c24d9f0c9572f949f8be8a6aa8d5741f4",
    "0111:cat:seed:doc1:today": "9dff4b58780c39ffa22c361d55b6662e7817fb29d9730fc55baa4874ae9c9c04",
    "0111:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0111:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0111:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0111:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "0111:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0111:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "0111:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "0111:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1000:cat:noseed:doc0:notoday": "9ac17bddd889f73913f3c971beecc107cee45ad153302f4dc95b0a519232faed",
    "1000:cat:noseed:doc0:today": "9ac17bddd889f73913f3c971beecc107cee45ad153302f4dc95b0a519232faed",
    "1000:cat:noseed:doc1:notoday": "f80ff881dfe1a86e866bf7871c7a132f7f06589bc8954576fa04be4b2559c56c",
    "1000:cat:noseed:doc1:today": "7b814365b30d4925cfc9ff4b32328d697a1d50499bb6195d3a32a476b38481b3",
    "1000:cat:seed:doc0:notoday": "1f1e37f1673cd762af6598113a7399bc07b1c085f0cb0902323dda6b12c1ee32",
    "1000:cat:seed:doc0:today": "1f1e37f1673cd762af6598113a7399bc07b1c085f0cb0902323dda6b12c1ee32",
    "1000:cat:seed:doc1:notoday": "123913cfe4b027d89e4ba6f94816df9bdcd98a07be2240bfc945f96ba8113366",
    "1000:cat:seed:doc1:today": "8337af1d4ca7291ee364daa394b6d2e0d4673195ef13d91beeba6a99a48dac63",
    "1000:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1000:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1000:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1000:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1000:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1000:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1000:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1000:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1001:cat:noseed:doc0:notoday": "a703ec3de8d59e479b237ce61d4cc823176227c01e758c97c725471a5f447a26",
    "1001:cat:noseed:doc0:today": "a703ec3de8d59e479b237ce61d4cc823176227c01e758c97c725471a5f447a26",
    "1001:cat:noseed:doc1:notoday": "9be6735a1c34cb318839fbe901022122b4412c50eba8b6f49ddc65971b368907",
    "1001:cat:noseed:doc1:today": "379653f3781e79a1a4365fa1bf25a0b8e2953854969ec16936ff09ce91371757",
    "1001:cat:seed:doc0:notoday": "951af13508c9e7d6e83605ff8676414435731c8122ce7f1796aefc7b0ef22a8a",
    "1001:cat:seed:doc0:today": "951af13508c9e7d6e83605ff8676414435731c8122ce7f1796aefc7b0ef22a8a",
    "1001:cat:seed:doc1:notoday": "67e2f294e83d3ffd2cbde282bdb87d31ee9bbeed4d44179955707f5d698a5d53",
    "1001:cat:seed:doc1:today": "0bfb426bf0632a97d8d9d3ac7b24cd66bc371b32231f176ef40110cc0b77e7c0",
    "1001:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1001:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1001:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1001:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1001:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1001:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1001:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1001:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1010:cat:noseed:doc0:notoday": "eece686a04ccc2b80d4008aabdd754d59e09984a60e52f9d2f52b223d2872e0f",
    "1010:cat:noseed:doc0:today": "eece686a04ccc2b80d4008aabdd754d59e09984a60e52f9d2f52b223d2872e0f",
    "1010:cat:noseed:doc1:notoday": "94feb271d524261de3bcb4f45c672f336b9872e2582bc9d819585b80a0d2b8d5",
    "1010:cat:noseed:doc1:today": "9d864adb705d4fe23bd1600765d3f674a1f8b423238314899aca437b97614383",
    "1010:cat:seed:doc0:notoday": "ac760acc0fe08b77f877680f6d4aeae5118e554325b1ff00a61436db2fcf154f",
    "1010:cat:seed:doc0:today": "ac760acc0fe08b77f877680f6d4aeae5118e554325b1ff00a61436db2fcf154f",
    "1010:cat:seed:doc1:notoday": "7f3ceeaa0d06898139f1295c8a184843688222905c1053edbd3a84e5b107a68f",
    "1010:cat:seed:doc1:today": "5cb72116e6bfb8652b631540ae6cb3563141e5d96f4c00f24bf601fce560bc37",
    "1010:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1010:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1010:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1010:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1010:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1010:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1010:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1010:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1011:cat:noseed:doc0:notoday": "e4dd4c45950d7196caca9521f69ad8b6f01ead3399ad94bf038a67dbde23cbea",
    "1011:cat:noseed:doc0:today": "e4dd4c45950d7196caca9521f69ad8b6f01ead3399ad94bf038a67dbde23cbea",
    "1011:cat:noseed:doc1:notoday": "cafeec59c5bbf23b5f1259c7c1128e274b7d0b2ff575cf538fbb08b5daf73d7b",
    "1011:cat:noseed:doc1:today": "a81a6dffad0d778adb82f17aa8627339da2aecbb5f1312e2206f99d68f60cf47",
    "1011:cat:seed:doc0:notoday": "9d5a29ceff8998ac1dbc67b81fb776101abc6f2fd9941d646bd82c4bcac3c419",
    "1011:cat:seed:doc0:today": "9d5a29ceff8998ac1dbc67b81fb776101abc6f2fd9941d646bd82c4bcac3c419",
    "1011:cat:seed:doc1:notoday": "ed175c74801cbb4493da4fc5d1180b640592bd90bba3dbd9a41e03f6e2fb06ee",
    "1011:cat:seed:doc1:today": "94e79b7b6407a377ee20f0f60f8819160061d6ea553446c0b3af69cc6ea063c5",
    "1011:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1011:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1011:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1011:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1011:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1011:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1011:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1011:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1100:cat:noseed:doc0:notoday": "9216ab2e9bd0647cfcbdead015ab92ea62e951d6101705eb2bd6d5b63f2c9181",
    "1100:cat:noseed:doc0:today": "9216ab2e9bd0647cfcbdead015ab92ea62e951d6101705eb2bd6d5b63f2c9181",
    "1100:cat:noseed:doc1:notoday": "dfd39e8077be0965379245ab1ba5ea298f867670474fcaf2b552999014a79bd6",
    "1100:cat:noseed:doc1:today": "3fb3efa2d5e7a620095ba6cf621fda9e957e42cb22a4452286a0dc3c137b661f",
    "1100:cat:seed:doc0:notoday": "8d50365b57e701cf46285040f73959a08050d89ab1d41a1f31dad14c9ed8423c",
    "1100:cat:seed:doc0:today": "8d50365b57e701cf46285040f73959a08050d89ab1d41a1f31dad14c9ed8423c",
    "1100:cat:seed:doc1:notoday": "170f23395d95b8e6b68761bdcd8e955aa856f9a420ba984bf9eab936f6730fe9",
    "1100:cat:seed:doc1:today": "0b5ad6c163378c903b43c49ea9a856ba6f56392066347e2c33b1deaec1b324a5",
    "1100:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1100:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1100:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1100:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1100:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1100:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1100:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1100:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1101:cat:noseed:doc0:notoday": "28326103fac81adc1cfc98ec5997148d344260c7b23ca8b785c437f5aaaccaa5",
    "1101:cat:noseed:doc0:today": "28326103fac81adc1cfc98ec5997148d344260c7b23ca8b785c437f5aaaccaa5",
    "1101:cat:noseed:doc1:notoday": "d7600e91f67ff93e7b433d97510ce238f1b9a8ed9dc2d644a63f04e70182e2af",
    "1101:cat:noseed:doc1:today": "a2a15db3924e8fdc369ea149bc0cf51f7f885bb32537dbc7a90004a48da1274a",
    "1101:cat:seed:doc0:notoday": "b472cb969082b17399bd7cefbba89dd7a36a28a343592ca7cbed91688d4dabea",
    "1101:cat:seed:doc0:today": "b472cb969082b17399bd7cefbba89dd7a36a28a343592ca7cbed91688d4dabea",
    "1101:cat:seed:doc1:notoday": "10c294b5a5cd7c32004e2fbf10acdca82fe3522a7f3fd3adccab41a5317b3a0a",
    "1101:cat:seed:doc1:today": "9f9a035ac6f9e640142651b60d89571f195228439486267677cba22e69913e9e",
    "1101:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1101:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1101:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1101:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1101:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1101:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1101:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1101:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1110:cat:noseed:doc0:notoday": "4da92715f29f06744c06b6a8d20c5452fdcc77e6acd7543ecc31b88c99aaa372",
    "1110:cat:noseed:doc0:today": "4da92715f29f06744c06b6a8d20c5452fdcc77e6acd7543ecc31b88c99aaa372",
    "1110:cat:noseed:doc1:notoday": "b238b4c10b393123c63f429b75f147bb5c874389ba8afa5447c07daf99d0ef5f",
    "1110:cat:noseed:doc1:today": "fc99937b3f80d98e114db86d8650b85040de0f2bff310c3e2e763a62e48312a2",
    "1110:cat:seed:doc0:notoday": "f0d874c4ca45eecbbfb6988458b2878cc88746b98826ae56420f8f417307f868",
    "1110:cat:seed:doc0:today": "f0d874c4ca45eecbbfb6988458b2878cc88746b98826ae56420f8f417307f868",
    "1110:cat:seed:doc1:notoday": "2ed71086dccd630a296b1837312a7b13452bbdafc9f88703580e72fb79c314a9",
    "1110:cat:seed:doc1:today": "e917ae685bab9125f54aa8de60601608840836a9e4dd9a87fe0f4b3bc20d7c55",
    "1110:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1110:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1110:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1110:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1110:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1110:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1110:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1110:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1111:cat:noseed:doc0:notoday": "d036bacab2aa1bfeff4aef0110cc76483dccf1532a1fcbca9ca0644152af0f08",
    "1111:cat:noseed:doc0:today": "d036bacab2aa1bfeff4aef0110cc76483dccf1532a1fcbca9ca0644152af0f08",
    "1111:cat:noseed:doc1:notoday": "514979e19cf2dc5c30762dd55d19f80e8696458e17eba9396c37a843f3eff91d",
    "1111:cat:noseed:doc1:today": "ee20001a02bb9813748ae9794c3396398a8edd1f669559bd609a983f1be3fc18",
    "1111:cat:seed:doc0:notoday": "e42b260cd7b6c4f19b18de6d4aee0a5265471d2a95fe4f8c9b3a695c4aebce66",
    "1111:cat:seed:doc0:today": "e42b260cd7b6c4f19b18de6d4aee0a5265471d2a95fe4f8c9b3a695c4aebce66",
    "1111:cat:seed:doc1:notoday": "99a7b9086a7b69163a5355b3e9a8a5b41dc8f8bea5b487ed4c3855a9b402eb0a",
    "1111:cat:seed:doc1:today": "c1b9f47cd31b651b4dec26224b3797c841d5637fa1624f4f7870fa2c21a8d849",
    "1111:nocat:noseed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1111:nocat:noseed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1111:nocat:noseed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1111:nocat:noseed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
    "1111:nocat:seed:doc0:notoday": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1111:nocat:seed:doc0:today": "d01912c58d24c2db08e75517bab5fcb88b4e70f7a08066cf28c23425d223176a",
    "1111:nocat:seed:doc1:notoday": "a05ac62afd8be90e78637e44439785a0eff9a760cd69e9274f988faa921633f5",
    "1111:nocat:seed:doc1:today": "7ee3926f48746916af93fc13c43a571b951c10a6c29745508759edc5a37860d3",
}

EXPECTED_ENTITY = {
    "empty": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "full": "814be443364c638fb08c033883c2903a03759d38f91a54885f783da07dfa6310",
}

EXPECTED_REVIEW = {
    "review_plan_plain": "42f24e9cbaf94a91dc76a15c1a967a95557f18997deee981d65b045cb38a15f1",
    "review_plan_rich": "164297f4d9f186a6c21d39be7f26f79c615c9d87d1bc72003c54eeddfb77f145",
    "review_sql_relaxed_0": "ee56307d94373ae1610ea810a48ffc703e8ff58f91909f5624d90014d8196835",
    "review_sql_relaxed_1": "039ed38fdd199e58fa330fbf549ac399318e3e1a7ba1777bdc44a59437d99be7",
    "review_evidence_sentence_ref": "a096144cf315e110f4faadfbca758481dcf37178746c8103fb672b007d32498b",
    "review_evidence_text": "3bb9c1538d5eeb525e4bb1b31400490f42b23ba6206256600c557e5c6574c2d4",
    "parse_with_repair_sys": "d8723f0dbc90ec05cc0d5313eb491471db370482948705b016a2f00b35703005",
}


def test_exported_prompt_constants_stay_byte_identical():
    actual = {
        "SQL_ALIAS_RULE": _sha(sg.SQL_ALIAS_RULE),
        "SQL_COLUMN_NAME_RULE": _sha(sg.SQL_COLUMN_NAME_RULE),
        "SQL_PURPOSE_RULE": _sha(sg.SQL_PURPOSE_RULE),
        "SQL_NO_WRITE_RULE": _sha(sg.SQL_NO_WRITE_RULE),
        "SQL_METRIC_REF_RULE": _sha(sg.SQL_METRIC_REF_RULE),
        "SQL_MULTI_METRIC_RULE": _sha(sg.SQL_MULTI_METRIC_RULE),
        "SQL_JOIN_RULE": _sha(sg.SQL_JOIN_RULE),
        "SQL_NUMERIC_ASSERTION_RULE": _sha(sg.SQL_NUMERIC_ASSERTION_RULE),
        "SQL_DATE_RULE": _sha(sg.SQL_DATE_RULE),
        "SQL_UNREGISTERED_RULE": _sha(sg.SQL_UNREGISTERED_RULE),
        "UNCLEAR_PART_NOTE": _sha(planning.UNCLEAR_PART_NOTE),
        "TOOL_LOOP_NOTE": _sha(planner_tool_agent.TOOL_LOOP_NOTE),
        "PERIOD_FORMAT": _sha(period.PERIOD_FORMAT),
        "RELATIVE_PERIOD_RULE": _sha(period.RELATIVE_PERIOD_RULE),
        "NO_PERIOD_RULE": _sha(period.NO_PERIOD_RULE),
        "CONFIRMED_FACTS_RULES": _sha(knowledge_agent.CONFIRMED_FACTS_RULES),
        "_OTHER_TABLES_NOTE": _sha(srs._OTHER_TABLES_NOTE),
        "_UNREGISTERED_METRIC_NOTE": _sha(srs._UNREGISTERED_METRIC_NOTE),
        "_REVIEW_HISTORY_NOTE": _sha(srs._REVIEW_HISTORY_NOTE),
        "_REVIEW_TODAY_NOTE": _sha(srs._REVIEW_TODAY_NOTE.format(today="2026-12-24")),
        "_REVIEW_UNCLEAR_NOTE": _sha(srs._REVIEW_UNCLEAR_NOTE),
        "_REVIEW_DOCUMENT_NOTE": _sha(srs._REVIEW_DOCUMENT_NOTE),
        "_JUDGE_SYSTEM_PROMPT": _sha(semantic_judge._JUDGE_SYSTEM_PROMPT),
    }
    assert actual == EXPECTED_CONSTANTS


@pytest.mark.parametrize("combo", list(itertools.product((False, True), repeat=4)))
def test_sql_and_action_loop_prompts_byte_identical_across_all_flag_combinations(
    monkeypatch, combo
):
    settings = get_settings()
    for name, value in zip(FLAGS, combo, strict=True):
        monkeypatch.setattr(settings, name, value)
    fkey = "".join("1" if v else "0" for v in combo)

    assert (
        _sha(sg.build_sql_generation_system_prompt(None)) == EXPECTED_SQL_DEFAULT[fkey]
    )

    for cat_name, shown, question in (
        ("full_none_q", None, None),
        ("subset_bal_q", {"sales_orders"}, "当前应收账款余额是多少"),
    ):
        assert (
            _sha(
                sg.build_sql_generation_system_prompt(
                    PLAIN_CATALOG, shown_tables=shown, question=question
                )
            )
            == EXPECTED_SQL_SNAPSHOT[f"{fkey}:{cat_name}"]
        )

    for seeded_name, seeded, question in (
        ("none", None, None),
        ("customers", {"customers"}, "2025年8月华东区销售额"),
    ):
        assert (
            _sha(
                data_tool_agent.build_data_tool_prompt(
                    PLAIN_CATALOG, seeded=seeded, question=question
                )
            )
            == EXPECTED_DATA_TOOL[f"{fkey}:{seeded_name}"]
        )

    for cat_val, cat_label in ((PLAIN_CATALOG, "cat"), (None, "nocat")):
        for seeded_val, seeded_label in ((set(), "noseed"), ({"sales_orders"}, "seed")):
            for has_doc in (False, True):
                for td_val, td_label in (
                    (None, "notoday"),
                    (date(2026, 12, 24), "today"),
                ):
                    key = f"{fkey}:{cat_label}:{seeded_label}:doc{int(has_doc)}:{td_label}"
                    assert (
                        _sha(
                            _build_system_prompt(
                                catalog=cat_val,
                                seeded_tables=seeded_val,
                                has_documents=has_doc,
                                question="销售额是多少",
                                today=td_val,
                            )
                        )
                        == EXPECTED_ACTION_LOOP[key]
                    )


def test_entity_and_semantic_review_prompts_byte_identical(monkeypatch):
    g_empty = EntityGrounding()
    g_full = EntityGrounding(
        exact=(("customers.name", "华东医疗器械客户009"),),
        short_matches=(
            ShortNameMatch(
                alias="华东精密",
                column="customers.name",
                value="华东精密有限公司",
            ),
        ),
        ambiguous=(
            AmbiguousEntityMatch(
                alias="华东",
                columns=("customers.name",),
                candidates=("华东A", "华东B"),
            ),
        ),
    )
    assert _sha(planner_entity_instruction(g_empty)) == EXPECTED_ENTITY["empty"]
    assert _sha(planner_entity_instruction(g_full)) == EXPECTED_ENTITY["full"]

    class _Captured(Exception):
        pass

    def capture_review(method: str, **kwargs) -> str:
        service = SemanticReviewService(gateway=object())  # type: ignore[arg-type]
        seen: dict[str, str] = {}

        def fake_chat(*, system_prompt, payload):
            seen["system_prompt"] = system_prompt
            raise _Captured

        monkeypatch.setattr(service, "_chat", fake_chat)
        with pytest.raises(_Captured):
            getattr(service, method)(**kwargs)
        return seen["system_prompt"]

    plan_base = {
        "action": "analyze",
        "route": "data_only",
        "resolved_question": "华东销售额",
    }
    plan_unclear = {
        **plan_base,
        "unclear_part": {"point": "费用", "missing_slots": ["time_range"]},
    }
    assert (
        _sha(
            capture_review(
                "review_plan",
                question="销售额是多少",
                proposed_plan=plan_base,
                catalog=CATALOG,
            )
        )
        == EXPECTED_REVIEW["review_plan_plain"]
    )
    assert (
        _sha(
            capture_review(
                "review_plan",
                question="文档里华东医疗器械客户009的销售额是多少",
                proposed_plan=plan_unclear,
                catalog=CATALOG,
                conversation_context={
                    "business_today": "2026-12-24",
                    "messages": [{"role": "user", "content": "看华东区"}],
                },
                history_summary=["之前看了华东区"],
                assumptions=[{"message": "默认2025年"}],
            )
        )
        == EXPECTED_REVIEW["review_plan_rich"]
    )

    settings = get_settings()
    for relaxed in (False, True):
        monkeypatch.setattr(settings, "metric_gate_relaxed_enabled", relaxed)
        assert (
            _sha(
                capture_review(
                    "review_sql",
                    question="销售额是多少",
                    plan=plan_base,
                    candidate=SQLCandidate(
                        sql="SELECT SUM(total_amount) FROM sales_orders",
                        purpose="销售额",
                    ),
                    catalog=CATALOG,
                )
            )
            == EXPECTED_REVIEW[f"review_sql_relaxed_{int(relaxed)}"]
        )

    for qual_mode in ("sentence_ref", "text"):
        monkeypatch.setattr(settings, "review_qualification_mode", qual_mode)
        assert (
            _sha(
                capture_review(
                    "review_evidence",
                    question="销售额是多少",
                    plan=plan_base,
                    data_result={"status": "ready", "evidence": []},
                    knowledge_result={
                        "status": "ready",
                        "answer": "资料显示增长。",
                        "evidences": [],
                    },
                    report={"confirmed_facts": []},
                )
            )
            == EXPECTED_REVIEW[f"review_evidence_{qual_mode}"]
        )

    seen_repair: list[str] = []
    service = SemanticReviewService(gateway=object())  # type: ignore[arg-type]
    monkeypatch.setattr(
        service,
        "_chat",
        lambda *, system_prompt, payload: (
            seen_repair.append(system_prompt)
            or '{"decision":"execute","reason":"ok","missing_requirements":[]}'
        ),
    )
    service._parse_with_repair(
        SQLSemanticReview, "not-json", "err", "BASE_SYS", {"k": "v"}
    )
    assert _sha(seen_repair[0]) == EXPECTED_REVIEW["parse_with_repair_sys"]


def _write_override_manifest(
    tmp_path, prompt_id: str, old_text: str, *, variables: list[str] | None = None
) -> PromptRegistry:
    manifest = json.loads((PROMPTS_DIR / "manifest.json").read_text(encoding="utf-8"))
    for item in manifest.values():
        src = PROMPTS_DIR / item["file"]
        dst = tmp_path / item["file"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())

    old_file = f"{prompt_id.replace('.', '/')}.v0_9_0.md"
    old_path = tmp_path / old_file
    old_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.write_text(old_text + "\n", encoding="utf-8")
    manifest[prompt_id]["versions"] = {
        "0.9.0": {
            "file": old_file,
            "variables": list(variables)
            if variables is not None
            else manifest[prompt_id]["variables"],
            "sha256": _sha(old_text),
        }
    }
    (tmp_path / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return PromptRegistry.load(tmp_path, overrides={prompt_id: "0.9.0"})


ADDED_PROMPT_IDS = (
    "sql.alias_rule",
    "sql.column_name_rule",
    "sql.purpose_rule",
    "sql.no_write_rule",
    "sql.metric_ref_rule",
    "sql.multi_metric_rule",
    "sql.join_rule",
    "sql.numeric_assertion_registered_prefix",
    "sql.numeric_assertion_rule",
    "sql.date_rule",
    "sql.unregistered_rule",
    "sql.generation_default_system",
    "sql.generation_snapshot_system",
    "data.tool_system",
    "analysis.action_loop_system",
    "analysis.action_loop_data_section",
    "analysis.action_loop_no_data_section",
    "analysis.action_loop_no_documents_section",
    "analysis.action_loop_document_period_section",
    "analysis.planner_entity_instruction",
    "analysis.planner_entity_exact_rule",
    "analysis.planner_entity_short_rule",
    "analysis.planner_entity_ambiguous_rule",
    "planner.tool_loop_note",
    "planner.unclear_part_note",
    "planner.period_format",
    "planner.relative_period_rule",
    "planner.no_period_rule",
    "knowledge.confirmed_facts_rule",
    "review.other_tables_note",
    "review.sql_unregistered_metric_note",
    "review.plan_history_note",
    "review.plan_today_note",
    "review.plan_unclear_note",
    "review.plan_document_note",
    "review.evidence_qualification_ref_rule",
    "review.evidence_qualification_text_rule",
    "review.json_repair_suffix",
    "evaluation.semantic_judge",
)


def test_runtime_prompt_override_propagates_to_builders(monkeypatch, tmp_path):
    old_text = "旧版 purpose 规则。"
    overridden = _write_override_manifest(
        tmp_path / "purpose", "sql.purpose_rule", old_text
    )
    monkeypatch.setattr(
        "app.modules.analysis.data.sql_generation.get_prompt_registry",
        lambda: overridden,
    )
    monkeypatch.setattr(
        "app.modules.analysis.data.tool_agent.get_prompt_registry",
        lambda: overridden,
    )
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.get_prompt_registry",
        lambda: overridden,
    )

    assert old_text in sg.build_sql_generation_system_prompt(PLAIN_CATALOG)
    assert old_text in data_tool_agent.build_data_tool_prompt(PLAIN_CATALOG)
    assert old_text in _build_system_prompt(
        catalog=PLAIN_CATALOG, seeded_tables=set(), has_documents=False
    )

    for prompt_id in (
        "planner.period_format",
        "planner.relative_period_rule",
        "planner.no_period_rule",
    ):
        marker = f"覆盖测试_{prompt_id}。"
        period_override = _write_override_manifest(
            tmp_path / prompt_id.replace(".", "_"), prompt_id, marker
        )
        monkeypatch.setattr(
            "app.modules.analysis.planner.planning.get_prompt_registry",
            lambda reg=period_override: reg,
        )
        monkeypatch.setattr(
            "app.modules.analysis.action_loop.get_prompt_registry",
            lambda reg=period_override: reg,
        )
        assert marker in planning._period_note({"business_today": "2026-12-24"})
        assert marker in _build_system_prompt(
            catalog=PLAIN_CATALOG,
            seeded_tables=set(),
            has_documents=True,
            today=date(2026, 12, 24),
        )
    get_prompt_registry.cache_clear()


@pytest.mark.parametrize("prompt_id", ADDED_PROMPT_IDS)
def test_all_added_prompts_accept_runtime_override(prompt_id, tmp_path):
    manifest = json.loads((PROMPTS_DIR / "manifest.json").read_text(encoding="utf-8"))
    variables = manifest[prompt_id]["variables"]
    placeholder_parts = " ".join(f"${{{name}}}" for name in variables)
    marker = f"OVERRIDE_MARKER_{prompt_id}"
    old_text = f"{marker} {placeholder_parts}".strip()

    default_registry = PromptRegistry.load(PROMPTS_DIR)
    overridden = _write_override_manifest(
        tmp_path, prompt_id, old_text, variables=variables
    )
    assert overridden.prompt_set_version != default_registry.prompt_set_version
    kwargs = {name: f"VAL_{name}" for name in variables}
    rendered = overridden.render(prompt_id, **kwargs)
    assert marker in rendered
    for value in kwargs.values():
        assert value in rendered
