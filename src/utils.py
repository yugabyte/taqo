import difflib
import hashlib
import json
import re
import statistics
import time
import traceback
import pglast
from copy import copy

import psycopg2
from psycopg2._psycopg import cursor

from config import Config
from db.database import Database
from objects import Query, FieldInTableHelper

PARAMETER_VARIABLE = r"[^'](\%\((.*?)\))"
WITH_ORDINALITY = r"[Ww][Ii][Tt][Hh]\s*[Oo][Rr][Dd][Ii][Nn][Aa][Ll][Ii][Tt][yY]\s*[Aa][Ss]\s*.*(.*)"

# Batch size for streaming result rows from the cursor without loading the
# entire result set into memory at once.
FETCH_BATCH_SIZE = 1000

NO_EXECUTION_TIME = -1


def current_milli_time():
    return (time.time_ns() // 1_000) / 1_000


def remove_with_ordinality(sql_str):
    while True:
        match = re.search(WITH_ORDINALITY, sql_str)
        if not match:
            break

        start, end = match.span(0)
        sql_str = (sql_str[:start] if start > 0 else "") + (
            sql_str[end:] if end < len(sql_str) else "")

    return sql_str


def get_result_for_consistency_check(cur, is_dml: bool, has_order_by: bool, has_limit: bool):
    # Returns (cardinality, result_hash). The hash is built incrementally and,
    # when the row order is deterministic, without materializing the whole
    # result set - so a large join result does not have to be held in memory.
    # The hashed byte stream is identical to md5(''.join(str(cell) ...)) that
    # earlier versions produced, so hashes stay comparable across runs.
    if is_dml:
        return cur.rowcount, get_md5(f"{cur.rowcount} updates")

    # if there is a limit without order by we can't validate results
    if has_limit and not has_order_by:
        return 0, get_md5("LIMIT_WITHOUT_ORDER_BY")

    cardinality = 0
    if has_order_by:
        # deterministic order - stream rows in batches and hash cell values in
        # row-major order without buffering the full result set
        md5 = hashlib.md5()
        while rows := cur.fetchmany(FETCH_BATCH_SIZE):
            for row in rows:
                cardinality += 1
                for column_value in row:
                    md5.update(str(column_value).encode('utf-8'))
        return cardinality, md5.hexdigest()

    # no order by - cell values must be sorted for a stable hash, which requires
    # buffering them; still hash incrementally to avoid the extra full-size
    # join and encode copies
    str_result = []
    while rows := cur.fetchmany(FETCH_BATCH_SIZE):
        for row in rows:
            cardinality += 1
            for column_value in row:
                str_result.append(str(column_value))

    str_result.sort()
    md5 = hashlib.md5()
    for value in str_result:
        md5.update(value.encode('utf-8'))
    return cardinality, md5.hexdigest()


def drain_result(cur, is_dml: bool):
    # Consume all rows from the cursor without materializing them, returning
    # only the cardinality. Used for timing/warmup iterations where the row
    # values are not needed, so a large result set is not held in memory. Rows
    # are still fully read so the timing includes data transfer.
    if is_dml:
        return cur.rowcount

    cardinality = 0
    while rows := cur.fetchmany(FETCH_BATCH_SIZE):
        cardinality += len(rows)

    return cardinality


def get_result(cur, is_dml: bool, separator: str = ""):
    if is_dml:
        return cur.rowcount, f"{cur.rowcount} updates"

    result = cur.fetchall()

    str_result = []
    cardinality = 0
    for row in result:
        cardinality += 1
        for column_value in row:
            str_result.append(f"{str(column_value)}")

    return cardinality, separator.join(str_result)


def _filter_outliers(execution_times, threshold_pct=100, min_median_ms=500):
    """Filter outliers by percentage deviation from median.
    Returns (clean_times, outlier_times).

    A value is an outlier if it deviates more than threshold_pct%
    from the median. Default 100% means flag anything >2x or <0.5x median.
    Skips filtering entirely when median is below min_median_ms — at that
    scale variations are just network/OS noise.
    """
    if len(execution_times) < 4:
        return list(execution_times), []

    med = statistics.median(execution_times)
    if med == 0 or med < min_median_ms:
        return list(execution_times), []

    clean = []
    outliers = []
    for t in execution_times:
        deviation_pct = abs(t - med) / med * 100
        if deviation_pct > threshold_pct:
            outliers.append(t)
        else:
            clean.append(t)

    # safety: don't filter if it would remove too many values
    if len(clean) < 2:
        return list(execution_times), []

    return clean, outliers


def calculate_avg_execution_time(cur,
                                 query: Query,
                                 sut_database: Database,
                                 query_str: str = None,
                                 num_retries: int = 0,
                                 connection=None) -> object:
    config = Config()

    query_str = query_str or query.get_query()
    query_str_lower = query_str.lower() if query_str is not None else None

    has_order_by = query.has_order_by
    has_limit = True if " limit " in query_str_lower else False

    with_analyze = query_with_analyze(query_str_lower)
    is_dml = query_is_dml(query_str_lower)
    measured_is_explain_analyze = with_analyze and query_str_lower.lstrip().startswith("explain")
    measured_returns_rowcount = is_dml and not measured_is_explain_analyze

    execution_times = []
    execution_plans = []
    actual_evaluations = 0

    # run at least one iteration
    num_retries = max(num_retries, 2)
    num_warmup = config.num_warmup
    execution_plan_collected = False
    stats_reset = False

    for iteration in range(num_retries + num_warmup):
        # noinspection PyUnresolvedReferences
        try:
            if config.yugabyte_collect_stats and iteration >= num_warmup and not stats_reset:
                sut_database.reset_query_statics(cur)
                stats_reset = True

            sut_database.prepare_query_execution(cur, query)

            if iteration == 0:
                # evaluate test query without analyze and collect result hash
                # using first iteration as a result collecting step
                # even if EXPLAIN ANALYZE is explain query
                query.parameters = evaluate_sql(cur, query.get_query(), raise_errors=True)
                query.result_cardinality, query.result_hash = \
                    get_result_for_consistency_check(cur, is_dml, has_order_by, has_limit)
            else:
                if iteration < num_warmup:
                    query.parameters = evaluate_sql(cur, query_str, raise_errors=True)
                    drain_result(cur, measured_returns_rowcount)
                else:
                    if not with_analyze and not execution_plan_collected:
                        collect_execution_plan(cur, connection, query, sut_database)
                        execution_plan_collected = True

                        # prepare execution again
                        sut_database.prepare_query_execution(cur, query)

                    start_time = current_milli_time()

                    evaluate_sql(cur, query_str, raise_errors=True)
                    config.logger.debug("SQL >> Getting results")

                    if with_analyze:
                        _, result = get_result(cur, measured_returns_rowcount, separator="\n")
                        execution_time = extract_execution_time_from_analyze(result)
                        execution_times.append(execution_time)
                        execution_plans.append((execution_time, result))
                    else:
                        drain_result(cur, measured_returns_rowcount)
                        execution_times.append(current_milli_time() - start_time)
        except psycopg2.errors.QueryCanceled as qc:
            # failed by timeout - it's ok just skip optimization
            query.execution_time_ms = -1
            query.error_message = f"Timeout: {qc}".strip()
            config.logger.debug(
                f"Skipping optimization due to timeout limitation:\n{query_str}")
            return False
        except psycopg2.errors.ConfigurationLimitExceeded as cle:
            query.execution_time_ms = NO_EXECUTION_TIME
            query.error_message = f"{type(cle).__name__}: {cle}".strip()
            config.logger.warning(f"Skipping optimization due to configuration limit {cle}:\n{query_str}")
            return False
        except psycopg2.errors.DatabaseError as ie:
            # Some serious problem occurred - probably an issue
            query.execution_time_ms = 0
            query.error_message = f"DatabaseError: {ie}".strip()
            config.logger.error(f"INTERNAL ERROR {ie}\nSQL query:\n{query_str}")
            traceback.print_exc(limit=None, file=None, chain=True)
            return False
        finally:
            rolled_back_tries = 0
            rolled_back = False
            while rolled_back_tries < 5:
                rolled_back_tries += 1
                try:
                    connection.rollback()
                    rolled_back = True
                    break
                except Exception as e:
                    time.sleep(2)
            if not rolled_back:
                config.logger.error(
                    f"INTERNAL ERROR Failed to rollback transaction after failed query execution:\n{query_str}")

            if iteration >= num_warmup:
                actual_evaluations += 1

    if with_analyze and NO_EXECUTION_TIME in execution_times:
        query.execution_times = execution_times
        query.execution_time_ms = NO_EXECUTION_TIME
        query.error_message = "No Execution Time in EXPLAIN ANALYZE output"
        query.execution_plan = sut_database.get_execution_plan(execution_plans[-1][1])
        config.logger.error(f"{query.error_message}\nSQL query:\n{query_str}")
        return False

    # Outlier detection: remove noisy results and run replacement iterations
    all_execution_times = list(execution_times)
    max_additional_runs = 5
    additional_runs = 0

    while additional_runs < max_additional_runs:
        clean_times, outliers = _filter_outliers(execution_times)
        if not outliers:
            break

        config.logger.info(
            f"Detected {len(outliers)} outlier(s) {outliers} in execution times "
            f"{execution_times}, running additional iteration(s)")

        execution_times = clean_times
        execution_plans = [(t, plan) for t, plan in execution_plans if t in clean_times]
        runs_needed = min(len(outliers), max_additional_runs - additional_runs)

        rerun_failed = False
        for _ in range(runs_needed):
            additional_runs += 1
            try:
                sut_database.prepare_query_execution(cur, query)

                start_time = current_milli_time()
                evaluate_sql(cur, query_str, raise_errors=True)

                if with_analyze:
                    _, result = get_result(cur, measured_returns_rowcount, separator="\n")
                    new_time = extract_execution_time_from_analyze(result)
                    if new_time == NO_EXECUTION_TIME:
                        rerun_failed = True
                        break
                    execution_plans.append((new_time, result))
                else:
                    drain_result(cur, measured_returns_rowcount)
                    new_time = current_milli_time() - start_time

                execution_times.append(new_time)
                all_execution_times.append(new_time)
            except (psycopg2.errors.QueryCanceled, psycopg2.errors.DatabaseError):
                config.logger.debug(
                    f"Outlier rerun failed, stopping additional runs:\n{query_str}")
                rerun_failed = True
                break
            finally:
                rolled_back_tries = 0
                rolled_back = False
                while rolled_back_tries < 5:
                    rolled_back_tries += 1
                    try:
                        connection.rollback()
                        rolled_back = True
                        break
                    except Exception as e:
                        time.sleep(2)
                if not rolled_back:
                    config.logger.error(
                        f"INTERNAL ERROR Failed to rollback transaction "
                        f"after failed query execution:\n{query_str}")
        if rerun_failed:
            break

    # Final cleanup — filter any outliers remaining from the last batch
    final_clean, _ = _filter_outliers(execution_times)
    if len(final_clean) >= 2:
        execution_times = final_clean

    if additional_runs > 0:
        config.logger.info(
            f"Outlier detection: {additional_runs} additional run(s), "
            f"final times {execution_times} (all raw times {all_execution_times})")

    query.execution_times = all_execution_times
    query.execution_time_ms = sum(execution_times) / len(execution_times)

    if with_analyze:
        # Keep a real measured plan representative of the filtered average.
        retained_plans = [(t, plan) for t, plan in execution_plans if t in execution_times]
        _, representative_plan = min(
            retained_plans, key=lambda sample: abs(sample[0] - query.execution_time_ms))
        query.execution_plan = sut_database.get_execution_plan(representative_plan)

    if config.yugabyte_collect_stats:
        sut_database.collect_query_statistics(cur, query, query_str)

    return True


def find_order_by_in_query(query_str_lower):
    try:
        statement_json = pglast.parser.parse_sql_json(query_str_lower)
        statement_dict = json.loads(statement_json)
        has_order_by = 'sortClause' in list(statement_dict["stmts"][0]['stmt'].values())[0]
    except Exception:
        has_order_by = False

    return has_order_by


def collect_execution_plan(cur,
                           connection,
                           query: Query,
                           sut_database: Database):
    try:
        evaluate_sql(cur, query.get_explain())
        query.execution_plan = sut_database.get_execution_plan(
            '\n'.join(str(item[0]) for item in cur.fetchall())
        )

        connection.rollback()
    except psycopg2.errors.QueryCanceled as e:
        # failed by timeout - it's ok just skip optimization
        Config().logger.debug(f"Getting execution plan failed with {e}")

        query.execution_time_ms = 0
        query.error_message = f"Timeout collecting execution plan: {e}".strip()
        query.execution_plan = sut_database.get_execution_plan("")


def query_with_analyze(query_str_lower):
    return query_str_lower is not None and \
        "explain" in query_str_lower and \
        ("analyze" in query_str_lower or "analyse" in query_str_lower)


def query_is_dml(query_str_lower):
    return "update" in query_str_lower or \
        "insert" in query_str_lower or \
        "delete" in query_str_lower


def extract_execution_time_from_analyze(result):
    extracted = NO_EXECUTION_TIME
    # anchor to line start so the top-level total is matched, not the
    # "Storage ... Execution Time" lines that DIST plans add
    matches = re.findall(r"^Execution\sTime:\s(\d+\.\d+)\sms", result, re.MULTILINE)
    if matches:
        return float(matches[0])

    return extracted


def calculate_client_execution_time(query):
    execution_plan = query.execution_plan.full_str
    client_time = query.execution_time_ms

    extracted = -1
    server_time = extract_execution_time_from_analyze(execution_plan)
    if server_time == -1:
        return extracted
    else:
        return server_time - client_time


def extract_actual_cardinality(result):
    matches = re.finditer(r"\(actual\stime.*rows=(\d+).*\)", result.split("\n")[0], re.MULTILINE)
    for matchNum, match in enumerate(matches, start=1):
        result = float(match.groups()[0])
        break

    return result


def get_tables(object, tables_in_sut):
    def _parse_tables(tables, object, tables_in_sut):
        if isinstance(object, list):
            for subfield in object:
                _parse_tables(tables, subfield, tables_in_sut)
        elif isinstance(object, dict):
            for key, value in object.items():
                if key == 'RangeVar':
                    table_name = value['relname']
                    alias = value['alias']['aliasname'] if value.get('alias') else table_name

                    for real_table in tables_in_sut:
                        if table_name == real_table.name:
                            table_copy = real_table.copy()
                            table_copy.alias = alias

                            tables.add(table_copy)

                _parse_tables(tables, value, tables_in_sut)

        return tables

    return _parse_tables(set(), object, tables_in_sut)


def get_fields(object, tables_in_query):
    def _parse_fields(fields, object, tables):
        if isinstance(object, list):
            for subfield in object:
                _parse_fields(fields, subfield, tables)
        elif isinstance(object, dict):
            for key, value in object.items():
                if key == 'ColumnRef':
                    value = value['fields']
                    if len(value) == 2:
                        table = value[0]["String"]["sval"]
                        if 'A_Star' in value[1]:
                            table = [table_object for table_object in tables if table_object.name == table]

                            # todo implement alias to alias
                            if table:
                                table = table[0]

                                for field_in_table in table.fields:
                                    fields.add(FieldInTableHelper(table, field_in_table.name))
                        elif 'String' in value[1]:
                            field = value[1]["String"]["sval"]
                            fields.add(FieldInTableHelper(table, field))
                    else:
                        if value[0].get("String"):
                            fields.add(FieldInTableHelper("UNKNOWN", value[0]["String"]["sval"]))
                        elif 'A_Star' in value[0]:
                            # TODO If star used then add all fields for all tables
                            for table in tables:
                                for table_field in table.fields:
                                    fields.add(FieldInTableHelper(table.name, table_field.name))

                _parse_fields(fields, value, tables)

        return fields

    fields_in_query = set()

    # crunch for select max(c1) from t1
    # search across all known tables and tables in query and add all possible combination
    for field_in_query in _parse_fields(set(), object, tables_in_query):
        if field_in_query.table_name == "UNKNOWN":
            for table_in_query in tables_in_query:
                for field in table_in_query.fields:
                    if field.name == field_in_query.field_name:
                        new_field = field_in_query.copy()
                        new_field.table_name = table_in_query.alias
                        fields_in_query.add(new_field)
        else:
            fields_in_query.add(field_in_query)

    return fields_in_query


def get_alias_table_names(sql_str, tables_in_sut):
    # 'WITH ORDINALITY' clauses get misinterpreted as
    # aliases so remove them from the query.
    sql_str = remove_with_ordinality(sql_str)

    _, _, sql_wo_parameters = parse_clear_and_parametrized_sql(sql_str)

    statement_json = pglast.parser.parse_sql_json(sql_wo_parameters)
    statement_dict = json.loads(statement_json)

    tables_in_query = get_tables(statement_dict, tables_in_sut)
    fields_in_query = get_fields(statement_dict, tables_in_query)

    # return usable table objects list
    table_objects_in_query = []
    for table_in_query in tables_in_query:
        table_copy = table_in_query.copy()

        new_fields = []
        for field_in_table in table_copy.fields:
            new_fields.extend(
                field_in_table
                for field in fields_in_query
                if table_copy.alias == field.table_name
                and field_in_table.name == field.field_name
            )
        table_copy.fields = new_fields

        table_objects_in_query.append(table_copy)

    return table_objects_in_query


def evaluate_sql(cur: cursor, sql: str, force_warning: bool = False, mute_exceptions: bool = False,
                 raise_errors: bool = False):
    # TODO https://github.com/yugabyte/yugabyte-db/issues/21041
    force_warning = force_warning or ("analyze" in sql.lower() and "explain" not in sql.lower())

    config = Config()

    parameters, sql, sql_wo_parameters = parse_clear_and_parametrized_sql(sql)

    if config.parametrized and parameters:
        try:
            config.logger.debug(f"SQL >> {sql}[{parameters}]")
            cur.execute(sql, parameters)
        except psycopg2.errors.QueryCanceled as e:
            if not mute_exceptions:
                config.logger.debug(f"UNSTABLE: {sql_wo_parameters}")
            _safe_rollback(cur.connection)
            raise e
        except psycopg2.errors.DuplicateDatabase as ddb:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql}[{parameters}]")
        except psycopg2.errors.ConfigurationLimitExceeded as cle:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql}[{parameters}]")
            if force_warning:
                config.has_warnings = True
            else:
                config.has_failures = True

            if config.exit_on_fail:
                exit(1)

            if raise_errors:
                raise
        except psycopg2.OperationalError as oe:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql}[{parameters}]")
            if force_warning:
                config.has_warnings = True
            else:
                config.has_failures = True

            if config.exit_on_fail:
                exit(1)

            if raise_errors:
                raise
        except Exception as e:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql}[{parameters}]")
            if force_warning:
                config.has_warnings = True
            else:
                config.has_failures = True

            if config.exit_on_fail:
                exit(1)

            raise e
    else:
        try:
            config.logger.debug(f"SQL >> {sql_wo_parameters}")
            cur.execute(sql_wo_parameters)
        except psycopg2.errors.QueryCanceled as e:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.debug(f"UNSTABLE: {sql_wo_parameters}")
            raise e
        except psycopg2.errors.DuplicateDatabase as ddb:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql_wo_parameters}")
        except psycopg2.errors.ConfigurationLimitExceeded as cle:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql_wo_parameters}")
            if force_warning:
                config.has_warnings = True
            else:
                config.has_failures = True

            if config.exit_on_fail:
                exit(1)

            if raise_errors:
                raise
        except psycopg2.OperationalError as oe:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql_wo_parameters}")
            if force_warning:
                config.has_warnings = True
            else:
                config.has_failures = True

            if config.exit_on_fail:
                exit(1)

            if raise_errors:
                raise
        except Exception as e:
            _safe_rollback(cur.connection)

            if not mute_exceptions:
                config.logger.exception(f"UNSTABLE: {sql_wo_parameters}")
            if force_warning:
                config.has_warnings = True
            else:
                config.has_failures = True

            if config.exit_on_fail:
                exit(1)

            raise e

    return parameters


def parse_clear_and_parametrized_sql(sql):
    parameters = []
    sql_wo_parameters = copy(sql)
    str_param_skew = 0
    str_wo_param_skew = 0
    changed_var_name = '%s'

    for match in re.finditer(PARAMETER_VARIABLE, sql, re.MULTILINE):
        var_value = match.groups()[1]

        if var_value.isnumeric():
            correct_value = int(var_value) if var_value.isdigit() else float(var_value)
        else:
            correct_value = var_value.replace("'", "")

        sql = changed_var_name.join(
            [sql[:str_param_skew + match.start(1)],
             sql[str_param_skew + match.end(1):]])
        str_param_skew += len(changed_var_name) - (match.end(1) - match.start(1))

        sql_wo_parameters = var_value.join(
            [sql_wo_parameters[:str_wo_param_skew + match.start(1)],
             sql_wo_parameters[str_wo_param_skew + match.end(1):]])
        str_wo_param_skew += len(var_value) - (match.end(1) - match.start(1))

        parameters.append(correct_value)

    return parameters, sql, sql_wo_parameters


def allowed_diff(config, original_execution_time, optimization_execution_time):
    if optimization_execution_time <= 0:
        return False

    return (abs(original_execution_time - optimization_execution_time) /
            optimization_execution_time) < config.skip_percentage_delta


def get_md5(string: str):
    return hashlib.md5(string.encode('utf-8')).hexdigest()


def get_bool_from_object(string: str | bool | int):
    return string in {True, 1, "True", "true", "TRUE", "T"}


def get_model_path(model):
    if model.startswith("/") or model.startswith("."):
        return model
    else:
        return f"sql/{model}"


def disabled_path(query):
    return query.execution_plan.get_estimated_cost() < 10000000000


def get_plan_diff(baseline, changed):
    return "\n".join(
        text for text in difflib.unified_diff(baseline.split("\n"), changed.split("\n")) if
        text[:3] not in ('+++', '---', '@@ '))


def seconds_to_readable_minutes(seconds):
    minutes = seconds // 60
    remaining_seconds = seconds % 60
    return f"{minutes} minute{'s' if minutes != 1 else ''} and {remaining_seconds:.2f} second{'s' if remaining_seconds != 1 else ''}"


def _safe_rollback(conn):
    """Attempt rollback, silently ignoring if connection is already closed."""
    try:
        if not conn.closed:
            conn.rollback()
    except psycopg2.InterfaceError:
        pass
