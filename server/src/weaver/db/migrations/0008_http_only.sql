-- ADR-054 stage 3: the files transport is removed; every phone feature is HTTP.
-- mobile_transport recorded the last per-feature choice so a switch back to
-- files could republish; summary_pending_projection held finished review
-- packages whose shared-folder file was still to be written (the packages
-- themselves stay in summary_package).
DROP TABLE mobile_transport;
DROP TABLE summary_pending_projection;
