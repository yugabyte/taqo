SELECT datctype as cname FROM pg_catalog.pg_database WHERE datname = pg_catalog.current_database()
	UNION
	SELECT datcollate as cname FROM pg_catalog.pg_database WHERE datname = pg_catalog.current_database()
