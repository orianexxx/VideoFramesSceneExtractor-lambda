FROM public.ecr.aws/lambda/python:3.10

# install deps
COPY requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install -r ${LAMBDA_TASK_ROOT}/requirements.txt

# copy your entire project into the lambda root
COPY . ${LAMBDA_TASK_ROOT}/

# give Lambda the right entry point
CMD [ "lambda_function.lambda_handler" ]
