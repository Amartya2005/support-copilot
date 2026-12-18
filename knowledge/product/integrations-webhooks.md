---
title: Webhooks and integrations
doc_type: article
product_area: integrations
plans: [business, enterprise]
effective_date: 2026-01-01
---

# Webhooks and integrations

## Webhook deliveries

Webhooks are retried up to 5 times over 24 hours when the receiving server does not answer
with a 2xx status. Failed deliveries are listed under Settings, Integrations, Webhooks.

## Signing secret

Every webhook request carries a signature header. Verify it with the signing secret shown on
the webhook's settings page.
