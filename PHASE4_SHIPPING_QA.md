# Phase 4: simulated carrier fallback

The existing mock-shipping gate is still required: a muted `.localhost` site with `ngs_enable_mock_shipping` enabled. No carrier API, customer delivery, or real label generation is present.

In an isolated QA site, `ngs_mock_unavailable_carriers` is a list of explicitly unavailable carriers. Omit it or set `[]` to use UPS. Set `["UPS"]` to cover a definite UPS outage; FedEx is used only when staff approved fallback for that individual shipment in its terms. If terms do not permit substitution or both carriers are unavailable, no label or fee is created. A malformed setting fails closed; it is not evidence that UPS failed safely.

Carrier and tracking are saved together on the original shipment. Retry, reprint and provider recovery do not create another label. Only dispatch posts a return fee and authorized freight, according to the existing PO and order billing rules. Customer and Desk views show the actual simulated carrier after label issuance. Old labels retain their carrier and tracking after migration.

Before a live integration, obtain separate approval and define how to distinguish a definitive carrier refusal from timeout or an ambiguous response. Never switch carriers if a prior label might exist, and do not use this simulator setting in production.
