-- Read-state only; sequence 0 stores the acknowledged event head.
CREATE TABLE IF NOT EXISTS option_local_notification_read (
    subject VARCHAR(128) NOT NULL,
    sequence BIGINT NOT NULL,
    through_sequence BIGINT NOT NULL DEFAULT 0,
    read_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (subject,sequence)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
