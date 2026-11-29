#define _POSIX_C_SOURCE 200809L
#define _XOPEN_SOURCE 700
#include <ctype.h>
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

/* No SQLite headers or link-time SQLite dependency: the cold host supplies the ABI. */
typedef struct sqlite3 sqlite3;
typedef struct sqlite3_stmt sqlite3_stmt;
enum { SQL_OK = 0, SQL_INTEGER = 1, SQL_ROW = 100, SQL_DONE = 101,
       SQL_OPEN_READONLY = 1, SQL_OPEN_READWRITE = 2, SQL_OPEN_CREATE = 4,
       SQL_OPEN_PRIVATECACHE = 0x40000 };
static struct {
    int (*open_v2)(const char *, sqlite3 **, int, const char *);
    int (*close)(sqlite3 *);
    int (*busy_timeout)(sqlite3 *, int);
    int (*db_readonly)(sqlite3 *, const char *);
    int (*prepare_v2)(sqlite3 *, const char *, int, sqlite3_stmt **, const char **);
    int (*step)(sqlite3_stmt *);
    int (*finalize)(sqlite3_stmt *);
    int (*column_type)(sqlite3_stmt *, int);
    int64_t (*column_int64)(sqlite3_stmt *, int);
    const unsigned char *(*column_text)(sqlite3_stmt *, int);
    const char *(*errmsg)(sqlite3 *);
} sql;

enum { MAX_MIGRATIONS = 4096, MAX_ENTRIES = 8192, MAX_CONSTANTS = 65536,
       DEADLINE_SECONDS = 10 };

static int fail(const char *message)
{
    fprintf(stderr, "schema-preflight: %s\n", message);
    return 1;
}

static void deadline(int signal_number)
{
    (void)signal_number;
    const char message[] = "schema-preflight: timed out\n";
    ssize_t written = write(STDERR_FILENO, message, sizeof(message) - 1);
    (void)written;
    _exit(1);
}

static int load_sqlite(void **library)
{
    *library = dlopen("libsqlite3.so.0", RTLD_NOW | RTLD_LOCAL);
    if (!*library)
        return fail("cannot load libsqlite3.so.0");
#define LOAD(name) do { \
    void *symbol = dlsym(*library, "sqlite3_" #name); \
    _Static_assert(sizeof(sql.name) == sizeof(symbol), "unsupported function pointer ABI"); \
    if (!symbol) return fail("missing sqlite3_" #name); \
    memcpy(&sql.name, &symbol, sizeof(symbol)); \
} while (0)
    LOAD(open_v2);
    LOAD(close);
    LOAD(busy_timeout);
    LOAD(db_readonly);
    LOAD(prepare_v2);
    LOAD(step);
    LOAD(finalize);
    LOAD(column_type);
    LOAD(column_int64);
    LOAD(column_text);
    LOAD(errmsg);
#undef LOAD
    return 0;
}

static int regular_file(int directory, const char *name)
{
    int fd = openat(directory, name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    struct stat info;
    if (fd < 0)
        return -1;
    if (fstat(fd, &info) || !S_ISREG(info.st_mode) || info.st_size <= 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static int positive_integer(const char *text, const char **end, int64_t *value)
{
    if (!isdigit((unsigned char)*text))
        return 1;
    errno = 0;
    char *tail;
    long long parsed = strtoll(text, &tail, 10);
    if (errno || parsed <= 0 || parsed > INT64_MAX)
        return 1;
    *value = (int64_t)parsed;
    *end = tail;
    return 0;
}

static int schema_version(int directory, int64_t *version)
{
    int fd = regular_file(directory, "constants.py");
    if (fd < 0)
        return fail("missing or unreadable constants.py");
    char contents[MAX_CONSTANTS + 1];
    size_t length = 0;
    ssize_t got;
    while (length < MAX_CONSTANTS &&
           (got = read(fd, contents + length, MAX_CONSTANTS - length)) > 0)
        length += (size_t)got;
    close(fd);
    if (length == MAX_CONSTANTS || got < 0 || memchr(contents, '\0', length))
        return fail("invalid or oversized constants.py");
    contents[length] = '\0';

    int found = 0;
    char *state;
    for (char *line = strtok_r(contents, "\n", &state); line;
         line = strtok_r(NULL, "\n", &state)) {
        if (strncmp(line, "SCHEMA_VERSION", 14))
            continue;
        const char *value = line + 14;
        if (*value != '=' && !isspace((unsigned char)*value))
            continue;
        while (isspace((unsigned char)*value))
            value++;
        if (*value++ != '=' || found++)
            return fail("SCHEMA_VERSION must be one positive integer literal");
        while (isspace((unsigned char)*value))
            value++;
        if (positive_integer(value, &value, version))
            return fail("invalid SCHEMA_VERSION");
        while (isspace((unsigned char)*value))
            value++;
        if (*value && *value != '#')
            return fail("SCHEMA_VERSION must be a positive integer literal");
    }
    return found == 1 ? 0 : fail("missing SCHEMA_VERSION");
}

static int compare_versions(const void *left, const void *right)
{
    int64_t a = *(const int64_t *)left, b = *(const int64_t *)right;
    return (a > b) - (a < b);
}

static int expected_versions(const char *contracts, int64_t *versions, size_t *count)
{
    int result = 1;
    int directory = open(contracts, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (directory < 0)
        return fail("missing contracts directory");
    DIR *migrations = NULL;
    int checker = regular_file(directory, "migrate.py");
    if (checker < 0) {
        fail("missing or unreadable migrate.py");
        goto done;
    }
    close(checker);
    int64_t version;
    if (schema_version(directory, &version))
        goto done;
    int fd = openat(directory, "migrations", O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0 || !(migrations = fdopendir(fd))) {
        if (fd >= 0)
            close(fd);
        fail("missing migrations directory");
        goto done;
    }
    unsigned entries = 0;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(migrations);
        if (!entry) {
            if (errno) {
                fail("cannot read migrations directory");
                goto done;
            }
            break;
        }
        if (++entries > MAX_ENTRIES) {
            fail("too many migration directory entries");
            goto done;
        }
        size_t length = strlen(entry->d_name);
        if (length < 4 || strcmp(entry->d_name + length - 4, ".sql"))
            continue;
        const char *tail;
        int64_t item;
        if (*count == MAX_MIGRATIONS ||
            positive_integer(entry->d_name, &tail, &item) ||
            *tail != '_' || tail + 1 >= entry->d_name + length - 4) {
            fail("invalid migration filename or too many migrations");
            goto done;
        }
        int migration = regular_file(dirfd(migrations), entry->d_name);
        if (migration < 0) {
            fail("missing or unreadable migration file");
            goto done;
        }
        close(migration);
        versions[(*count)++] = item;
    }
    qsort(versions, *count, sizeof(*versions), compare_versions);
    if (!*count || versions[*count - 1] != version) {
        fail("migration files do not match SCHEMA_VERSION");
        goto done;
    }
    for (size_t i = 1; i < *count; i++) {
        if (versions[i] == versions[i - 1]) {
            fail("duplicate migration version");
            goto done;
        }
    }
    result = 0;
done:
    if (migrations)
        closedir(migrations);
    close(directory);
    return result;
}

static int prepare(sqlite3 *db, const char *query, sqlite3_stmt **statement)
{
    if (sql.prepare_v2(db, query, -1, statement, NULL) != SQL_OK)
        return fail(sql.errmsg(db));
    return 0;
}

static int command(sqlite3 *db, const char *query)
{
    sqlite3_stmt *statement = NULL;
    int result = prepare(db, query, &statement);
    if (!result && sql.step(statement) != SQL_DONE)
        result = fail(sql.errmsg(db));
    if (sql.finalize(statement) != SQL_OK)
        result = 1;
    return result;
}

static int self_test(void)
{
    sqlite3 *db = NULL;
    sqlite3_stmt *statement = NULL;
    int result = 1;
    if (sql.open_v2(":memory:", &db, SQL_OPEN_READWRITE | SQL_OPEN_CREATE, NULL) != SQL_OK) {
        fail("cannot open in-memory SQLite database");
        goto done;
    }
    if (prepare(db, "SELECT 1", &statement))
        goto done;
    if (sql.step(statement) != SQL_ROW || sql.column_type(statement, 0) != SQL_INTEGER ||
        sql.column_int64(statement, 0) != 1 || sql.step(statement) != SQL_DONE) {
        fail("SQLite in-memory read failed");
        goto done;
    }
    result = 0;
done:
    if (sql.finalize(statement) != SQL_OK)
        result = 1;
    if (sql.close(db) != SQL_OK)
        result = 1;
    return result;
}

static int check_database(const char *path, const int64_t *versions, size_t count)
{
    sqlite3 *db = NULL;
    sqlite3_stmt *statement = NULL;
    int result = 1;
    char resolved[PATH_MAX];
    int fd = regular_file(AT_FDCWD, path);
    if (fd < 0 || !realpath(path, resolved)) {
        if (fd >= 0)
            close(fd);
        return fail("missing, unreadable or non-regular database");
    }
    close(fd);
    /* READONLY, not immutable: committed WAL frames are part of this snapshot. */
    if (sql.open_v2(resolved, &db, SQL_OPEN_READONLY | SQL_OPEN_PRIVATECACHE, NULL) != SQL_OK) {
        fail("cannot open database read-only");
        goto done;
    }
    if (sql.db_readonly(db, "main") != 1 || sql.busy_timeout(db, 1000) != SQL_OK ||
        command(db, "PRAGMA query_only=ON") || command(db, "PRAGMA trusted_schema=OFF") ||
        command(db, "BEGIN")) {
        fail("cannot establish read-only transaction");
        goto done;
    }
    if (prepare(db, "SELECT type, rootpage FROM main.sqlite_schema "
                    "WHERE name='schema_migrations'", &statement))
        goto done;
    if (sql.step(statement) != SQL_ROW ||
        !sql.column_text(statement, 0) ||
        strcmp((const char *)sql.column_text(statement, 0), "table") ||
        sql.column_int64(statement, 1) <= 0 || sql.step(statement) != SQL_DONE) {
        fail("missing or unexpected schema_migrations table");
        goto done;
    }
    sql.finalize(statement);
    statement = NULL;
    /* Check only the migration btree, not application tables or extension workloads. */
    if (prepare(db, "PRAGMA main.quick_check('schema_migrations')", &statement))
        goto done;
    if (sql.step(statement) != SQL_ROW || !sql.column_text(statement, 0) ||
        strcmp((const char *)sql.column_text(statement, 0), "ok") ||
        sql.step(statement) != SQL_DONE) {
        fail("corrupt schema_migrations table");
        goto done;
    }
    sql.finalize(statement);
    statement = NULL;
    if (prepare(db, "SELECT version FROM main.schema_migrations", &statement))
        goto done;
    unsigned char seen[MAX_MIGRATIONS] = {0};
    size_t applied = 0;
    int step;
    while ((step = sql.step(statement)) == SQL_ROW) {
        if (applied++ >= count || sql.column_type(statement, 0) != SQL_INTEGER) {
            fail("unexpected migration row");
            goto done;
        }
        int64_t version = sql.column_int64(statement, 0);
        const int64_t *match = bsearch(&version, versions, count, sizeof(*versions), compare_versions);
        if (!match || seen[match - versions]) {
            fail("unknown or duplicate applied migration");
            goto done;
        }
        seen[match - versions] = 1;
    }
    if (step != SQL_DONE || applied != count) {
        fail("unreadable or missing applied migrations");
        goto done;
    }
    sql.finalize(statement);
    statement = NULL;
    result = command(db, "ROLLBACK");
done:
    if (sql.finalize(statement) != SQL_OK)
        result = 1;
    if (sql.close(db) != SQL_OK)
        result = 1;
    return result;
}

int main(int argc, char **argv)
{
    int testing = argc == 2 && !strcmp(argv[1], "--self-test");
    if (!testing && argc != 3) {
        fprintf(stderr, "usage: schema-preflight <db-file> <contracts-directory> | --self-test\n");
        return 2;
    }
    struct sigaction action = {0};
    action.sa_handler = deadline;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGALRM, &action, NULL))
        return fail("cannot install deadline");
    alarm(DEADLINE_SECONDS);
    void *library = NULL;
    int64_t versions[MAX_MIGRATIONS];
    size_t count = 0;
    int result = load_sqlite(&library);
    if (!result)
        result = testing ? self_test() :
            (expected_versions(argv[2], versions, &count) ||
             check_database(argv[1], versions, count));
    if (library)
        dlclose(library);
    return result;
}
