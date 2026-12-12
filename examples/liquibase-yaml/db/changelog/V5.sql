--liquibase formatted sql

--changeset demo:5 dbms:mysql
ALTER TABLE shipments DROP PRIMARY KEY;
--rollback ALTER TABLE shipments ADD PRIMARY KEY (id);

--changeset demo:6 dbms:oracle
DROP TABLE shipments;
