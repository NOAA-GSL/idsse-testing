1. Add OCONUS profiles (at least 1 for each region)
    a. Alaska
    b. Hawaii
    c. Guam
    d. Puerto Rico
    e. ensure make commands (i.e. hunt, time, etc) are sensitive to REGION=
2. Investigation into failed is more important than those that succeed
3. Resource profiler (top pods / node while profile creation is running, identify resource bottelnecks)
    - right now it looks like DAS is CPU throttled, plenty of memory (maybe can borrow 1 vCPU from DAS web?)
4. Failure pattern recognition, are there reoccuring themes of our failures?
5. Criteria guard rails?
6. (In Progress via make hunt) Test loop, create profiles until failures occur (make hunt)



TODO: LEFT OFF THURSDAY EVENING
- test profiles still catching up, run make explain for last 18 hours(?) started test at like 2pm thursday
- also behavior while test is running:
data-access-service-deployment-75bb8447fd-mvpj9                   1m           2315Mi
data-access-webservice-deployment-59b8fc46d6-2hfj8                2495m        9165Mi    (max 2500 / 10Gi)