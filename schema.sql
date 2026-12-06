-- Reference SQL schema (informational - tables are auto-created via SQLAlchemy db.create_all()).
-- Database default: doujin
-- Charset: utf8mb4 / utf8mb4_unicode_ci

CREATE TABLE IF NOT EXISTS users (
  id INT AUTO_INCREMENT PRIMARY KEY,
  username VARCHAR(64) NOT NULL UNIQUE,
  email VARCHAR(128) NOT NULL UNIQUE,
  password_hash VARCHAR(255) NOT NULL,
  is_admin TINYINT(1) DEFAULT 0,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS series (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(255) NOT NULL UNIQUE,
  slug VARCHAR(255) NOT NULL UNIQUE,
  description TEXT,
  cover_url VARCHAR(512),
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS tags (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL,
  slug VARCHAR(160) NOT NULL,
  type VARCHAR(20) DEFAULT 'genre',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_tag_type_slug (type, slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS manga (
  id INT AUTO_INCREMENT PRIMARY KEY,
  slug VARCHAR(255) NOT NULL UNIQUE,
  title VARCHAR(512) NOT NULL,
  source_url VARCHAR(512) NOT NULL UNIQUE,
  source_id VARCHAR(64),
  cover_url VARCHAR(512),
  cover_local VARCHAR(512),
  description TEXT,
  artist VARCHAR(255),
  parody VARCHAR(255),
  series_id INT,
  page_count INT DEFAULT 0,
  views INT DEFAULT 0,
  is_cached TINYINT(1) DEFAULT 0,
  is_published TINYINT(1) DEFAULT 1,
  posted_at DATETIME,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  INDEX (created_at),
  INDEX (source_id),
  INDEX (artist),
  INDEX (parody),
  FOREIGN KEY (series_id) REFERENCES series(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS pages (
  id INT AUTO_INCREMENT PRIMARY KEY,
  manga_id INT NOT NULL,
  page_number INT NOT NULL,
  image_url VARCHAR(512) NOT NULL,
  local_path VARCHAR(512),
  UNIQUE KEY uq_page (manga_id, page_number),
  FOREIGN KEY (manga_id) REFERENCES manga(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS manga_tags (
  manga_id INT NOT NULL,
  tag_id INT NOT NULL,
  PRIMARY KEY (manga_id, tag_id),
  FOREIGN KEY (manga_id) REFERENCES manga(id) ON DELETE CASCADE,
  FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS view_logs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  manga_id INT,
  ip VARCHAR(64),
  user_agent VARCHAR(255),
  viewed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  INDEX (manga_id),
  INDEX (viewed_at),
  FOREIGN KEY (manga_id) REFERENCES manga(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS scrape_logs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  finished_at DATETIME,
  status VARCHAR(32) DEFAULT 'running',
  items_added INT DEFAULT 0,
  items_updated INT DEFAULT 0,
  message TEXT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS settings (
  `key` VARCHAR(64) PRIMARY KEY,
  value TEXT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
