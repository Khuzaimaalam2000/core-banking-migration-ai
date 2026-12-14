SELECT
    CAST(TXN_SEQ AS VARCHAR) AS transaction_id,
    CAST(ACCT_NO AS VARCHAR) AS account_id,
    CAST(strptime(CAST(POST_DT AS VARCHAR), '%Y%m%d') AS DATE) AS booking_date,
    CAST(strptime(CAST(coalesce(VAL_DT, POST_DT) AS VARCHAR), '%Y%m%d') AS DATE) AS value_date,
    CAST(abs(TXN_AMT) AS DECIMAL(18,2)) AS amount,
    CASE WHEN TXN_AMT < 0 THEN 'DEBIT' ELSE 'CREDIT' END AS direction,
    upper(trim(CCY)) AS currency,
    CASE trim(TXN_CD) WHEN '100' THEN 'TRANSFER' WHEN '200' THEN 'CASH' WHEN '300' THEN 'CARD'
         WHEN '400' THEN 'FEE' WHEN '500' THEN 'INTEREST' END AS transaction_type,
    NARR1 || coalesce(NARR2, '') AS narrative
FROM legacy.TXNHIST
WHERE CAST(ACCT_NO AS VARCHAR) IN (SELECT account_id FROM account)
