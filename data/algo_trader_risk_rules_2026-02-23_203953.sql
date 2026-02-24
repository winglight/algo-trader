/*M!999999\- enable the sandbox mode */ 
-- MariaDB dump 10.19-12.0.2-MariaDB, for osx10.20 (arm64)
--
-- Host: 127.0.0.1    Database: algo_trader
-- ------------------------------------------------------
-- Server version	11.4.8-MariaDB-ubu2404

/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET @OLD_CHARACTER_SET_RESULTS=@@CHARACTER_SET_RESULTS */;
/*!40101 SET @OLD_COLLATION_CONNECTION=@@COLLATION_CONNECTION */;
/*!40101 SET NAMES utf8mb4 */;
/*!40103 SET @OLD_TIME_ZONE=@@TIME_ZONE */;
/*!40103 SET TIME_ZONE='+00:00' */;
/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;
/*!40014 SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0 */;
/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;
/*M!100616 SET @OLD_NOTE_VERBOSITY=@@NOTE_VERBOSITY, NOTE_VERBOSITY=0 */;

--
-- Table structure for table `risk_rules`
--

DROP TABLE IF EXISTS `risk_rules`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8mb4 */;
CREATE TABLE `risk_rules` (
  `id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,
  `symbol` varchar(191) DEFAULT NULL,
  `enabled` tinyint(1) NOT NULL DEFAULT 1,
  `position_limit` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`position_limit`)),
  `loss_limit` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`loss_limit`)),
  `stop_loss_offset` double DEFAULT NULL,
  `take_profit_offset` double DEFAULT NULL,
  `stop_loss_price` double DEFAULT NULL,
  `take_profit_price` double DEFAULT NULL,
  `max_loss_percent` double DEFAULT NULL,
  `max_time_span` int(11) DEFAULT NULL,
  `trailing_stop` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`trailing_stop`)),
  `auto_trailing` tinyint(1) NOT NULL DEFAULT 0,
  `atr_params` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`atr_params`)),
  `atr_day_percentage` double DEFAULT NULL,
  `session_decay` double DEFAULT NULL,
  `rule_type` varchar(64) NOT NULL DEFAULT 'fixed',
  `min_adx` double DEFAULT NULL,
  `max_adx` double DEFAULT NULL,
  `min_atr_ratio` double DEFAULT NULL,
  `max_atr_ratio` double DEFAULT NULL,
  `max_bullish_fractals` double DEFAULT NULL,
  `max_bearish_fractals` double DEFAULT NULL,
  `notes` text DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_risk_rules_enabled` (`enabled`),
  KEY `idx_risk_rules_symbol_rule_type` (`symbol`,`rule_type`)
) ENGINE=InnoDB AUTO_INCREMENT=15 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `risk_rules`
--

/*!40000 ALTER TABLE `risk_rules` DISABLE KEYS */;
set autocommit=0;
INSERT INTO `risk_rules` VALUES
(1,NULL,0,NULL,NULL,20,2,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,'exit_template',NULL,NULL,NULL,NULL,NULL,NULL,'exit_config: {\"template_name\": \"\\u56fa\\u5b9aRR-20-2-T5\", \"template_description\": null, \"exit_mode\": \"fixed_rr\", \"stop_loss_mode\": \"offset\", \"take_profit_mode\": \"rr\", \"stop_loss_offset\": 20.0, \"take_profit_offset\": 2.0, \"stop_loss_price\": null, \"take_profit_price\": null, \"trailing_enabled\": true, \"trailing_offset\": 5.0, \"break_even_enabled\": false, \"break_even_trigger_r\": null, \"partial_take_profits\": []}','2026-02-19 20:19:13','2026-02-20 01:32:51'),
(10,'MNQ',1,'{\"max_net\": 1.0}',NULL,40,2,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,'strategy_exit',NULL,NULL,NULL,NULL,NULL,NULL,'exit_config: {\"template_id\": \"1\", \"exit_mode\": \"fixed_rr\", \"stop_loss_mode\": \"offset\", \"take_profit_mode\": \"rr\", \"stop_loss_offset\": 40.0, \"take_profit_offset\": 2.0, \"trailing_enabled\": true, \"trailing_offset\": 5.0, \"break_even_enabled\": false, \"partial_take_profits\": [], \"strategy_signal_exit_enabled\": true, \"dom_signal_exit_enabled\": true, \"candle_signal_exit_enabled\": true, \"reverse_signal_policy\": \"close_only\", \"user_notes\": null}','2026-02-19 22:12:57','2026-02-22 18:13:08'),
(12,NULL,0,NULL,NULL,10,2,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,'exit_template',NULL,NULL,NULL,NULL,NULL,NULL,'exit_config: {\"template_name\": \"\\u56fa\\u5b9aRR-10-2-T5-P123\", \"template_description\": null, \"exit_mode\": \"fixed_rr\", \"stop_loss_mode\": \"offset\", \"take_profit_mode\": \"rr\", \"stop_loss_offset\": 10.0, \"take_profit_offset\": 2.0, \"stop_loss_price\": null, \"take_profit_price\": null, \"trailing_enabled\": true, \"trailing_offset\": 5.0, \"break_even_enabled\": true, \"break_even_trigger_r\": 1.0, \"partial_take_profits\": [{\"mode\": \"partial\", \"r\": 2, \"fraction\": 50}, {\"mode\": \"partial\", \"r\": 3, \"fraction\": 50}]}','2026-02-20 01:54:50','2026-02-20 01:54:52'),
(13,'M2K',1,'{\"max_net\": 1.0}',NULL,20,2,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,'strategy_exit',NULL,NULL,NULL,NULL,NULL,NULL,'exit_config: {\"template_id\": \"1\", \"exit_mode\": \"fixed_rr\", \"stop_loss_mode\": \"offset\", \"take_profit_mode\": \"rr\", \"stop_loss_offset\": 20.0, \"take_profit_offset\": 2.0, \"trailing_enabled\": true, \"trailing_offset\": 5.0, \"break_even_enabled\": false, \"partial_take_profits\": [], \"strategy_signal_exit_enabled\": true, \"dom_signal_exit_enabled\": true, \"candle_signal_exit_enabled\": true, \"reverse_signal_policy\": \"close_only\", \"user_notes\": null}','2026-02-22 15:47:06','2026-02-22 18:13:50'),
(14,'MES',1,NULL,NULL,20,2,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,'strategy_exit',NULL,NULL,NULL,NULL,NULL,NULL,'exit_config: {\"template_id\": \"12\", \"exit_mode\": \"fixed_rr\", \"stop_loss_mode\": \"offset\", \"take_profit_mode\": \"rr\", \"stop_loss_offset\": 20.0, \"take_profit_offset\": 2.0, \"trailing_enabled\": true, \"trailing_offset\": 5.0, \"break_even_enabled\": true, \"break_even_trigger_r\": 1.0, \"partial_take_profits\": [{\"mode\": \"partial\", \"r\": 2, \"fraction\": 50}, {\"mode\": \"partial\", \"r\": 3, \"fraction\": 50}], \"strategy_signal_exit_enabled\": true, \"dom_signal_exit_enabled\": true, \"candle_signal_exit_enabled\": true, \"reverse_signal_policy\": \"close_only\", \"user_notes\": null}','2026-02-22 15:47:38','2026-02-22 15:47:38');
/*!40000 ALTER TABLE `risk_rules` ENABLE KEYS */;
commit;
/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;

/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;
/*!40014 SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS */;
/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */;
/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
/*!40101 SET CHARACTER_SET_RESULTS=@OLD_CHARACTER_SET_RESULTS */;
/*!40101 SET COLLATION_CONNECTION=@OLD_COLLATION_CONNECTION */;
/*M!100616 SET NOTE_VERBOSITY=@OLD_NOTE_VERBOSITY */;

-- Dump completed on 2026-02-23 20:40:04
