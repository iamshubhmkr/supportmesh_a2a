-- SupportMesh seed data. Two SQLite tables stand in for Logistics + Finance systems.
-- In production these live behind each department's own database + MCP server.

DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS payments;

CREATE TABLE orders (
    order_id    TEXT PRIMARY KEY,
    customer    TEXT NOT NULL,
    item        TEXT NOT NULL,
    status      TEXT NOT NULL,          -- placed | packed | shipped | delivered
    carrier     TEXT,
    tracking    TEXT,
    eta         TEXT
);

CREATE TABLE payments (
    charge_id   TEXT PRIMARY KEY,
    order_id    TEXT NOT NULL,
    customer    TEXT NOT NULL,
    amount_inr  REAL NOT NULL,
    card_last4  TEXT NOT NULL,
    status      TEXT NOT NULL,          -- captured | refunded
    created_at  TEXT NOT NULL
);

-- Flagship scenario: order #4521 was charged TWICE and has not shipped.
INSERT INTO orders VALUES
 ('4521', 'asha',  'Wireless Headphones', 'packed',   'BlueDart', NULL,        NULL),
 ('4490', 'asha',  'USB-C Cable',         'delivered','Delhivery','DLV99117',  '2026-06-01'),
 ('4533', 'rahul', 'Mechanical Keyboard', 'shipped',  'BlueDart', 'BD55231',   '2026-06-16');

INSERT INTO payments VALUES
 ('chg_1001', '4521', 'asha',  2499.0, '4242', 'captured', '2026-06-10T09:14:00'),
 ('chg_1002', '4521', 'asha',  2499.0, '4242', 'captured', '2026-06-10T09:15:11'), -- duplicate
 ('chg_0980', '4490', 'asha',   199.0, '4242', 'captured', '2026-05-30T12:00:00'),
 ('chg_1100', '4533', 'rahul', 5999.0, '8888', 'captured', '2026-06-12T18:30:00');
