# -*- coding: utf-8 -*-
"""五方参与者的记账身份：商家 / 平台 / 代理 / 骑手 / 税款。平台与税款不是组织节点，用固定实体记账。"""

PARTIES = ("merchant", "platform", "agent", "rider", "tax")

PLATFORM_ENTITY = "PLATFORM"
TAX_ENTITY = "TAX"
HOUSE_ENTITIES = (PLATFORM_ENTITY, TAX_ENTITY)     # 平台自有科目：允许记负，不适用欠款池
