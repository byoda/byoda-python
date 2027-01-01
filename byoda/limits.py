'''
Non-specific data types

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2023, 2024, 2025, 2026
:license    : GPLv3
'''

# Limits applied to schemas
# Max length of the name of a data element in a schema
MAX_FIELD_NAME_LENGTH: int = 64

# Maximum number of data elements of an object
MAX_OBJECT_FIELD_COUNT: int = 1024

# Maximum number of relations that can be used in
# a query request
MAX_RELATIONS_QUERY_COUNT: int = 1024

# Maxmimum lenght of the relations in a query
MAX_RELATIONS_QUERY_LEN: int = 1024

# Maximum number of objects that a pod returns for a query
MAX_PAGE_LENGTH: int = 1000

# Maximum length of the patterns for the 'regex' and 'glob' filters
MAX_PATTERN_LENGTH: int = 256

# Maximum duration in seconds of a query with a 'regex' filter, as some regular
# expressions take a very long time to evaluate
MAX_REGEX_QUERY_TIME: float = 2.0

# Maximum lifetime in seconds of a 3rd-party access token
MAX_APP_TOKEN_EXPIRATION: int = 15

# Maximum length of the password in a login request
MAX_PASSWORD_LENGTH: int = 4096

# Failed logins with the password of the pod account are counted for this
# number of seconds
LOGIN_FAILURE_WINDOW: int = 15 * 60

# Maximum number of failed logins from one client in LOGIN_FAILURE_WINDOW
MAX_LOGIN_FAILURES_PER_CLIENT: int = 10

# Maximum number of failed logins from all clients in LOGIN_FAILURE_WINDOW
MAX_LOGIN_FAILURES: int = 100
