### This is to be considered while running the benchamrk.

- rocks db can have two cache layers ( engine's and os page cache ).
- lldb depends on os's page cache. so try to give them equal oppurtunities on caching eod their read / write
  patterns are different, so os might behave in favour for one negine have to check this.
- check wheather those two dbs writing anything other than the data into the disk, if it be a noise, if it can be stopped we do so like 
  database logs.
- 
