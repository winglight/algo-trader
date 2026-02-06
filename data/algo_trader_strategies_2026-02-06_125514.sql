/*M!999999- enable the sandbox mode */
-- MariaDB dump 10.19-12.0.2-MariaDB, for osx10.20 (arm64)
--
-- Host: 192.168.50.70    Database: algo_trader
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
-- Table structure for table `strategies`
--

DROP TABLE IF EXISTS `strategies`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!40101 SET character_set_client = utf8mb4 */;
CREATE TABLE `strategies` (
  `id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,
  `strategy_type` varchar(191) NOT NULL,
  `strategy_origin` varchar(32) NOT NULL DEFAULT 'internal',
  `title` varchar(191) NOT NULL,
  `description` text DEFAULT NULL,
  `file_path` text DEFAULT NULL,
  `enabled` tinyint(1) NOT NULL DEFAULT 1,
  `parameters` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`parameters`)),
  `schedule` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`schedule`)),
  `screener_profile` longtext DEFAULT NULL,
  `screener_schedule` longtext DEFAULT NULL,
  `scanner_filter_definitions` text DEFAULT NULL,
  `child_strategy_type` varchar(191) DEFAULT NULL,
  `child_parameters` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`child_parameters`)),
  `max_children` int(11) DEFAULT NULL,
  `selection_limit` int(11) DEFAULT NULL,
  `primary_symbol` varchar(191) DEFAULT NULL,
  `data_source` varchar(191) DEFAULT NULL,
  `trigger_count` int(11) NOT NULL DEFAULT 0,
  `last_triggered_at` datetime DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  `scanner_tag_filters` text DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_strategies_enabled` (`enabled`),
  KEY `idx_strategies_updated_at` (`updated_at`)
) ENGINE=InnoDB AUTO_INCREMENT=14 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `strategies`
--

/*!40000 ALTER TABLE `strategies` DISABLE KEYS */;
set autocommit=0;
INSERT INTO `strategies` (`id`,`strategy_type`,`strategy_origin`,`title`,`description`,`file_path`,`enabled`,`parameters`,`schedule`,`screener_profile`,`screener_schedule`,`scanner_filter_definitions`,`child_strategy_type`,`child_parameters`,`max_children`,`selection_limit`,`primary_symbol`,`data_source`,`trigger_count`,`last_triggered_at`,`created_at`,`updated_at`,`scanner_tag_filters`) VALUES
(1,'dom_structure','internal','Dom1',NULL,'dom1.py',1,'{\"symbol\": \"MYM\", \"subscription_id\": \"MYM\", \"cooldown_seconds\": 60.0, \"max_loss_streak\": 2, \"signal_frequency_seconds\": 120.0, \"default_quantity\": 1, \"quantity_scale_exponent\": 1.0, \"quantity_scale_bounds\": [0.5, 2.0], \"min_processing_interval\": 0.05, \"cooldown_scale_exponent\": 2.0, \"cooldown_scale_bounds\": [0.5, 2.0], \"trend_threshold\": 2.0, \"structure_window_seconds\": 10.0, \"structure_tolerance_ticks\": 2.0, \"min_signal_conditions\": 4, \"depth_levels\": 15, \"stacking_intensity_threshold\": 15.0, \"ofi_threshold\": 6.0, \"obi_long_threshold\": 0.6, \"obi_short_threshold\": 0.45, \"volatility_window_seconds\": 30.0, \"volatility_scale_bounds\": [0.75, 1.5], \"fake_breakout_max\": 0.6, \"momentum_tick_threshold\": 0.25, \"threshold_model_enabled\": false, \"threshold_model_refresh_seconds\": 1.0, \"target_ofi_quantile\": 0.75, \"target_stacking_quantile\": 0.75, \"target_obi_long_quantile\": 0.7, \"target_obi_short_quantile\": 0.3, \"recent_metrics_maxlen\": 128, \"regime_volatility_breakpoints\": [0.9, 1.2], \"regime_trend_breakpoints\": [0.1, 0.25], \"adaptive_threshold_smoothing\": 0.5, \"adaptive_threshold_hysteresis_ticks\": 0.25, \"regime_condition_overrides\": {}, \"exit_config\": {\"mode\": \"fixed_rr\", \"risk_amount\": 40.0, \"rr_ratio\": 2.0}}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'MYM',NULL,0,NULL,'2025-12-07 12:47:43','2026-02-05 13:26:09',NULL),
(2,'dom_momentum','internal','Dom2',NULL,'dom2.py',1,'{\"symbol\": \"MES\", \"pressure_threshold\": 70.0, \"adaptive_threshold_enabled\": true, \"volatility_window_seconds\": 30.0, \"volatility_scale_bounds\": \"0.75,1.5\", \"volatility_regime_breakpoints\": \"0.9,1.2\", \"volatility_regime_multipliers\": \"[object Object]\", \"disabled_regimes\": [], \"volatility_smoothing\": 0.2, \"order_quantity\": 1, \"cooldown_seconds\": 120, \"use_relative_imbalance\": false, \"min_total_depth\": 0.0, \"ml_probability_threshold\": 0.55, \"ml_features\": \"imbalance,normalized_imbalance,adaptive_threshold,volatility_scale,threshold_multiplier,quantity_scale,total_depth\", \"ml_timeout\": 0.3, \"exit_config\": {\"mode\": \"fixed_rr\", \"risk_amount\": 20.0, \"rr_ratio\": 2.0}, \"signal_frequency_seconds\": 60.0}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'MES',NULL,0,NULL,'2025-12-07 12:48:05','2026-02-05 03:14:15',NULL),
(3,'mean_reversion','internal','Mrs',NULL,'mrs.py',1,'{\"symbol\": \"NQ\", \"interval\": \"5m\", \"history_limit\": 200, \"cooldown_seconds\": 60.0, \"max_loss_streak\": 3, \"signal_frequency_seconds\": 120.0, \"health_check_interval\": 30.0, \"lookback\": 20, \"entry_zscore\": 1.5, \"exit_zscore\": 0.5, \"order_quantity\": 1, \"exit_config\": {\"mode\": \"fixed_rr\", \"risk_amount\": 30.0, \"rr_ratio\": 2.0, \"atr_length\": 14, \"atr_multiplier\": 1.0, \"trailing_multiplier\": 1.5}}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'NQ',NULL,0,NULL,'2025-12-07 12:49:23','2026-01-28 04:01:37',NULL),
(4,'buy_the_dip','internal','BuyTheDip','当价格回踩短期均线且动量指标恢复向上时自动买入，结合成交量差确认买盘','buy_the_dip.py',1,'{\"symbol\": \"MES\", \"interval\": \"5m\", \"history_limit\": 240, \"cooldown_seconds\": 120.0, \"max_loss_streak\": 3, \"signal_frequency_seconds\": 120.0, \"health_check_interval\": 30.0, \"default_quantity\": 1, \"rsi_period\": 14, \"rsi_oversold\": 35.0, \"ma_fast_period\": 20, \"ma_slow_period\": 50, \"dip_threshold\": 0.001, \"cvd_window\": 20, \"cvd_z_entry\": 0.0, \"trend_tolerance\": 0.001, \"exit_config\": {\"mode\": \"atr\", \"risk_amount\": 5.0, \"rr_ratio\": 2.0, \"atr_length\": 14, \"atr_multiplier\": 1.5, \"trailing_multiplier\": 1.5}}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'MES',NULL,0,NULL,'2025-12-07 12:50:16','2026-02-04 00:12:39',NULL),
(5,'five_minute_momentum','internal','5Momentum',NULL,'5_momentum.py',1,'{\"symbol\": \"MNQ\", \"interval\": \"5m\", \"history_limit\": 6000, \"cooldown_seconds\": 300.0, \"max_loss_streak\": 2, \"signal_frequency_seconds\": 120.0, \"health_check_interval\": 30.0, \"default_quantity\": 1, \"rsi_period\": 14, \"rsi_long_threshold\": 70.0, \"rsi_short_threshold\": 30.0, \"ema_touch_lookback\": 3, \"ema_touch_tolerance\": 0.0015, \"momentum_body_ratio\": 0.6, \"momentum_push_threshold\": 0.001, \"stop_buffer_pct\": 0.0008, \"risk_reward_ratio\": 2.0, \"bias_tolerance\": 0.0005, \"exit_config\": {\"mode\": \"atr\", \"risk_amount\": 20.0, \"rr_ratio\": 2.0, \"atr_length\": 14, \"atr_multiplier\": 3.0, \"trailing_multiplier\": 1.5}}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'MNQ',NULL,0,NULL,'2025-12-07 12:53:13','2026-02-04 00:11:47',NULL),
(6,'brr_strategy','internal','Brr',NULL,'brr.py',1,'{\"symbol\": \"M2K\", \"interval\": \"5m\", \"history_limit\": 6000, \"cooldown_seconds\": 120.0, \"max_loss_streak\": 3, \"signal_frequency_seconds\": 120.0, \"health_check_interval\": 30.0, \"default_quantity\": 1, \"entry_timeframe\": \"5m\", \"level_lookback\": 12, \"breakout_body_ratio\": 0.5, \"breakout_buffer_pct\": 0.0002, \"trend_tolerance\": 0.0005, \"retest_window\": 8, \"rejection_window\": 5, \"retest_tolerance_pct\": 0.0025, \"weak_pullback_body_ratio\": 0.5, \"rejection_body_ratio\": 0.45, \"rejection_wick_ratio\": 0.2, \"use_fibonacci_confirmation\": false, \"fib_tolerance_ratio\": 0.2, \"stop_buffer_pct\": 0.0006, \"risk_reward_ratio\": 2.0, \"exit_config\": {\"mode\": \"fixed_rr\", \"risk_amount\": 5.0, \"rr_ratio\": 2.0, \"atr_length\": 14, \"atr_multiplier\": 1.0, \"trailing_multiplier\": 1.5}, \"dispatch_history_candles\": true, \"allow_subscription_snapshots\": true}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'M2K',NULL,0,NULL,'2025-12-07 12:53:27','2026-01-25 00:44:07',NULL),
(7,'dynamic_orb_breakout','internal','DynamicOrb',NULL,'dynamic_orb.py',1,'{\"symbol\": \"M2K\", \"interval\": \"5m\", \"history_limit\": 400, \"cooldown_seconds\": 60.0, \"max_loss_streak\": 3, \"signal_frequency_seconds\": 180.0, \"health_check_interval\": 30.0, \"enable_orb5_signals\": true, \"enable_orb15_signals\": true, \"enable_orb30_signals\": true, \"enable_orb60_signals\": true, \"session_mode\": \"Auto-Detect\", \"custom_session\": \"0930-1600\", \"enable_extended_hours\": false, \"extended_pre_market\": \"0400-0930\", \"extended_after_hours\": \"1600-2000\", \"enable_breakout\": true, \"enable_retest\": true, \"breakout_buffer\": 0.2, \"retest_buffer\": 0.0, \"atr_length\": 14, \"atr_multiplier\": 1.5, \"volume_ma_length\": 20, \"volume_multiplier\": 1.0, \"strong_volume_multiplier\": 1.5, \"fixed_risk\": 200.0, \"risk_pct\": 1.0, \"exit_config\": {\"mode\": \"none\", \"risk_amount\": 40.0, \"rr_ratio\": 2.0, \"atr_length\": 14, \"atr_multiplier\": 1.0, \"trailing_multiplier\": 1.5}}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'M2K',NULL,0,NULL,'2025-12-07 12:54:22','2026-01-28 04:01:31',NULL),
(8,'orb_fvg_breakout','internal','OrbBreakout',NULL,'orb_breakout.py',1,'{\"symbol\": \"MNQ\", \"interval\": \"5m\", \"history_limit\": 400, \"cooldown_seconds\": 180.0, \"max_loss_streak\": 3, \"signal_frequency_seconds\": 120.0, \"health_check_interval\": 30.0, \"default_quantity\": 1, \"session_open_time\": \"09:30\", \"session_timezone\": \"America/New_York\", \"opening_range_minutes\": 15, \"trade_window_minutes\": 390, \"fvg_tolerance_points\": 0.5, \"risk_threshold_points\": 30.0, \"exit_config\": {\"mode\": \"fixed_rr\", \"risk_amount\": 40.0, \"rr_ratio\": 2.0, \"atr_length\": 14, \"atr_multiplier\": 1.0, \"trailing_multiplier\": 1.5}}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,'{}',NULL,NULL,'MNQ',NULL,0,NULL,'2025-12-07 12:54:57','2026-02-05 00:39:35',NULL),
(12,'screener','internal','TopGap','TopGap',NULL,1,'{}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}','{\"instrument\": \"STK\", \"location_code\": \"STK.US.MAJOR\", \"scan_code\": \"TOP_PERC_GAIN\", \"number_of_rows\": 3, \"priceBelow\": 10}',NULL,NULL,NULL,NULL,NULL,NULL,'--',NULL,0,NULL,'2026-01-20 07:41:17','2026-01-26 04:08:28',NULL),
(13,'pair_trading','internal','PairMnqNvda',NULL,NULL,1,'{\"symbol\": \"MNQ\", \"symbol2\": \"NVDA\", \"interval\": \"1m\", \"intervals\": \"1m\", \"interval2\": \"1m\", \"intervals2\": null, \"spread_threshold\": 0.003, \"position_size\": 1, \"lookback\": 20}','{\"skip_weekends\": true, \"windows\": [{\"start\": \"00:00:00\", \"end\": \"23:59:00\"}], \"timezone\": \"UTC\"}',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'MNQ',NULL,0,NULL,'2026-01-27 05:55:08','2026-01-27 05:55:08',NULL);
/*!40000 ALTER TABLE `strategies` ENABLE KEYS */;
commit;
/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;

/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;
/*!40014 SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS */;
/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */;
/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
/*!40101 SET CHARACTER_SET_RESULTS=@OLD_CHARACTER_SET_RESULTS */;
/*!40101 SET COLLATION_CONNECTION=@OLD_COLLATION_CONNECTION */;
/*M!100616 SET NOTE_VERBOSITY=@OLD_NOTE_VERBOSITY */;

-- Dump completed on 2026-02-06 12:55:21
