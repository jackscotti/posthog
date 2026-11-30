WIZARD_RESULT_VERSION = 1

# The Wizard caps the result at 64K characters. A character is at most 4 bytes in UTF-8.
MAX_RESULT_BYTES = 4 * 64 * 1024
MAX_RESULT_TITLE_LENGTH = 200
# Billed product keys are short; the value is echoed into logs when pricing refuses it.
MAX_RESULT_BILLING_TYPE_LENGTH = 100
